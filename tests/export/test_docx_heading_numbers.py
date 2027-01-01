"""The numbers Word shows on the headings, captions and lists of an exported DOCX.

Word works a paragraph's number out from the numbering definitions; the text holds none. So the
tests read ``numbering.xml``, the styles and the paragraphs' own ``numPr`` as Word does, and compare
the headings with the numbers the HTML export writes into the references to them.
"""

import re

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn

from paradoc import MY_DOCX_TMPL, OneDoc

HEADING_STYLES = ("Heading 1", "Heading 2", "Heading 3", "Appendix", "Appendix X.1", "Appendix X.2")


def _val(element, path):
    """The ``w:val`` of the element at ``path`` ("w:pPr/w:numPr/w:numId"), None without one."""
    for tag in path.split("/"):
        element = element.find(qn(tag)) if element is not None else None
    return element.get(qn("w:val")) if element is not None else None


def _format(number: int, num_format: str) -> str:
    if num_format == "upperLetter":
        return chr(64 + number)
    if num_format == "lowerLetter":
        return chr(96 + number)
    assert num_format == "decimal", num_format
    return str(number)


class _Numbering:
    """The paragraph numbers of a document, worked out in document order."""

    def __init__(self, document):
        root = document.part.numbering_part.element
        self.styles = {s.get(qn("w:styleId")): s for s in document.styles.element.findall(qn("w:style"))}
        self.abstract = {
            a.get(qn("w:abstractNumId")): {int(lvl.get(qn("w:ilvl"))): lvl for lvl in a.findall(qn("w:lvl"))}
            for a in root.findall(qn("w:abstractNum"))
        }
        self.nums = {n.get(qn("w:numId")): n for n in root.findall(qn("w:num"))}
        self.counters = {}  # abstractNumId -> {level: count}; every num of the definition shares them
        self.used = set()

    def _reference(self, paragraph):
        """(numId, level) of a paragraph: its own, else the one of its style or a style that is based on."""
        num_id = _val(paragraph, "w:pPr/w:numPr/w:numId")
        if num_id is not None:
            return num_id, int(_val(paragraph, "w:pPr/w:numPr/w:ilvl") or 0)
        style_id = _val(paragraph, "w:pPr/w:pStyle")
        while style_id in self.styles:
            style = self.styles[style_id]
            num_id = _val(style, "w:pPr/w:numPr/w:numId")
            if num_id is not None:
                if num_id in self.nums:
                    # The level that names the style wins over the style's own w:ilvl.
                    for ilvl, lvl in self.abstract[_val(self.nums[num_id], "w:abstractNumId")].items():
                        if _val(lvl, "w:pStyle") == style_id:
                            return num_id, ilvl
                return num_id, int(_val(style, "w:pPr/w:numPr/w:ilvl") or 0)
            style_id = _val(style, "w:basedOn")
        return None, 0

    def next(self, paragraph) -> str:
        """The number shown on the next paragraph, "" without one."""
        num_id, ilvl = self._reference(paragraph)
        if num_id not in self.nums:
            return ""
        num = self.nums[num_id]
        anum_id = _val(num, "w:abstractNumId")
        levels, counters = self.abstract[anum_id], self.counters.setdefault(anum_id, {})
        starts = {i: int(_val(lvl, "w:start") or 1) for i, lvl in levels.items()}
        for override in num.findall(qn("w:lvlOverride")):
            start = _val(override, "w:startOverride")
            if start is not None:
                starts[int(override.get(qn("w:ilvl")))] = int(start)
                if num_id not in self.used:  # a start override counts at the first use of its num
                    counters.pop(int(override.get(qn("w:ilvl"))), None)
        self.used.add(num_id)

        counters[ilvl] = counters[ilvl] + 1 if ilvl in counters else starts[ilvl]
        for deeper in [i for i in counters if i > ilvl]:
            del counters[deeper]
        for upper in range(ilvl):
            counters.setdefault(upper, starts[upper])
        if _val(levels[ilvl], "w:numFmt") == "bullet":
            return "*"
        return re.sub(
            r"%(\d)",
            lambda m: _format(counters[int(m[1]) - 1], _val(levels[int(m[1]) - 1], "w:numFmt")),
            _val(levels[ilvl], "w:lvlText"),
        )


def _numbered(path) -> list[tuple[str, str, str]]:
    """(style name, number, text) of each paragraph with text in the body of a DOCX."""
    document = Document(path)
    numbering = _Numbering(document)
    out = [(p.style.name, numbering.next(p._p), p.text) for p in document.paragraphs]
    return [row for row in out if row[2].strip()]


def _headings(path) -> list[str]:
    return [f"{number} {text}" for style, number, text in _numbered(path) if style in HEADING_STYLES]


def _one(tmp_path, files) -> OneDoc:
    for name, text in {"00-main/main.md": "# Main\n\nText.\n", **files}.items():
        path = tmp_path / "doc" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


def _docx(tmp_path, files, **kwargs):
    one = _one(tmp_path, files)
    one.compile("doc", export_format="docx", update_docx_with_com=False, **kwargs)
    return one.dist_dir / "doc.docx"


def _html_headings(tmp_path, files) -> list[str]:
    """The headings with the numbers the HTML export gives in references to them."""
    headings = re.findall(r"^(#+) (.+?) \{#(sec:\w+)\}$", "\n".join(files.values()), re.M)
    refs = "\n\n".join(f"@{label}" for _, _, label in headings)
    one = _one(tmp_path / "html", {**files, "00-main/zz_refs.md": refs + "\n"})
    one.compile("doc", export_format="html")
    page = (one.dist_dir / "doc.html").read_text(encoding="utf-8")
    numbers = dict(re.findall(r'<a\s+href="#(sec:\w+)">sec\.\s*([\w.]+)</a>', page))
    return [
        f"{'Appendix ' if level == '#' and numbers[label].isalpha() else ''}{numbers[label]} {title}"
        for level, title, label in headings
    ]


MAIN = "# One {#sec:one}\n\n## Two {#sec:two}\n\n### Three {#sec:three}\n\n## Four {#sec:four}\n"
APPENDIX = """# First {#sec:first}

## Alpha {#sec:alpha}

### Beta {#sec:beta}

### Gamma {#sec:gamma}

## Delta {#sec:delta}

### Epsilon {#sec:epsilon}
"""
SECOND = "# Second {#sec:second}\n\n## Zeta {#sec:zeta}\n\n### Eta {#sec:eta}\n\n## Theta {#sec:theta}\n"

MAIN_HEADINGS = ["1 One", "1.1 Two", "1.1.1 Three", "1.2 Four"]
FIRST_HEADINGS = ["Appendix A First", "A.1 Alpha", "A.1.1 Beta", "A.1.2 Gamma", "A.2 Delta", "A.2.1 Epsilon"]
SECOND_HEADINGS = ["Appendix B Second", "B.1 Zeta", "B.1.1 Eta", "B.2 Theta"]


@pytest.mark.parametrize(
    "appendix",
    [
        {"01-app/a.md": APPENDIX + "\n" + SECOND},
        {"01-app/a.md": APPENDIX, "01-app/b.md": SECOND},
        {
            "01-app/a.md": APPENDIX.partition("## Delta")[0],
            "01-app/b.md": "## Delta" + APPENDIX.partition("## Delta")[2],
        }
        | {"01-app/c.md": SECOND},
    ],
    ids=["one-file", "file-per-appendix", "appendix-over-two-files"],
)
def test_appendix_headings(tmp_path, appendix):
    files = {"00-main/main.md": MAIN, **appendix}
    expected = MAIN_HEADINGS + FIRST_HEADINGS + SECOND_HEADINGS
    assert _headings(_docx(tmp_path, files)) == expected
    assert _html_headings(tmp_path, files) == expected


def test_appendix_starting_with_a_level_2_heading(tmp_path):
    """Its headings keep their levels. Only the part after the letter is compared: how a level that has
    had no heading yet is counted is left to the reader of the file."""
    path = _docx(tmp_path, {"01-app/a.md": "## Alpha\n\n### Beta\n\n## Gamma\n\n# Next\n\n## Delta\n"})
    headings = [re.sub(r"^(Appendix )?[A-Z]\b", r"\1_", h) for h in _headings(path)[1:]]
    assert headings == ["_.1 Alpha", "_.1.1 Beta", "_.2 Gamma", "Appendix _ Next", "_.1 Delta"]


def test_caption_takes_the_letter_of_its_appendix(tmp_path):
    table = "| A | B |\n|---|---|\n| {0} | 2 |\n\nTable: {0} {{#tbl:{0}}}\n\n"
    files = {
        "01-app/a.md": "# First\n\n## Alpha\n\n" + table.format("red"),
        "01-app/b.md": "# Second\n\n## Beta\n\n" + table.format("green") + "## Gamma\n\n" + table.format("blue"),
    }
    document = Document(_docx(tmp_path, files))
    numbering = _Numbering(document)
    # What Word makes of the caption's fields: STYLEREF gives the letter of the "Appendix" heading
    # above, SEQ counts the tables since the last top-level heading (\\s 1).
    letter, count, captions = None, 0, []
    for paragraph in document.paragraphs:
        number = numbering.next(paragraph._p)
        if paragraph.style.name == "Appendix":
            letter, count = number.removeprefix("Appendix "), 0
        elif paragraph.style.name == "Table Caption":
            fields = [i.text for i in paragraph._p.iter(qn("w:instrText"))]
            assert '"Appendix"' in fields[0] and "SEQ Table" in fields[1] and "\\s 1" in fields[1], fields
            count += 1
            captions.append(f"{letter}.{count} {paragraph.text.split(': ')[1]}")
        elif paragraph.style.name == "Appendix X.1":
            assert number.startswith(f"{letter}."), (number, paragraph.text)
    assert captions == ["A.1 red", "B.1 green", "B.2 blue"]


def _template(tmp_path, change):
    """The package's template with its appendix styles changed by ``change(style, level)``."""
    document = Document(MY_DOCX_TMPL)
    for level, name in enumerate(["Appendix", "Appendix X.1", "Appendix X.2", "Appendix X.3"]):
        change(document.styles[name], document, level)
    document.save(tmp_path / "template.docx")
    return tmp_path / "template.docx"


def _own_outline_level(style, document, level):
    style.base_style = document.styles["Normal"]
    outline = OxmlElement("w:outlineLvl")
    outline.set(qn("w:val"), str(level))
    style.element.pPr.append(outline)


def _based_on_a_heading_two_steps_up(style, document, level):
    between = document.styles.add_style(f"Between {level}", style.type)
    between.base_style = document.styles[f"Heading {level + 1}"]
    style.base_style = between


def _linked_to_a_level_only(style, document, level):
    style.base_style = document.styles["Normal"]


@pytest.mark.parametrize(
    "change",
    [_own_outline_level, _based_on_a_heading_two_steps_up, _linked_to_a_level_only],
    ids=["own-outline-level", "inherited-outline-level", "level-of-the-definition"],
)
def test_template_of_ones_own(tmp_path, change):
    template = _template(tmp_path, change)
    files = {"01-app/a.md": APPENDIX, "01-app/b.md": SECOND}
    path = _docx(tmp_path, files, main_tmpl=template, app_tmpl=template)
    assert _headings(path) == ["1 Main", *FIRST_HEADINGS, *SECOND_HEADINGS]


LISTS = """
1. {0} one
2. {0} two

Between.

1. {0} three
2. {0} four

- {0} bullet
- {0} dot

::: {{custom-style="Numbered list"}}
{0} five

{0} six
:::
"""


def test_lists_still_restart(tmp_path):
    """Lists start at 1 again, and so does the template's list style in each appended file."""
    files = {
        "00-main/a.md": "# Main\n" + LISTS.format("a"),
        "00-main/b.md": "# More\n" + LISTS.format("b"),
        "00-main/main.md": "# Last\n\nText.\n",
        "01-app/a.md": "# First\n\n## Alpha\n" + LISTS.format("c"),
    }
    path = _docx(tmp_path, files)
    got = [(number, text) for style, number, text in _numbered(path) if re.match(r"[abc] \w+$", text)]
    numbers = {"one": "1.", "two": "2.", "three": "1.", "four": "2.", "five": "1.", "six": "2."}
    words = ["one", "two", "three", "four", "bullet", "dot", "five", "six"]
    assert got == [(numbers.get(word, "*"), f"{part} {word}") for part in "abc" for word in words]
    assert _headings(path) == ["1 Main", "2 More", "3 Last", "Appendix A First", "A.1 Alpha"]


def _check_numbering_xml(document, *roots):
    """Every id in numbering.xml is unique, and every numId and styleId used in ``roots`` exists."""
    numbering = document.part.numbering_part.element
    anum_ids = [a.get(qn("w:abstractNumId")) for a in numbering.findall(qn("w:abstractNum"))]
    assert len(anum_ids) == len(set(anum_ids)), anum_ids
    num_ids = [n.get(qn("w:numId")) for n in numbering.findall(qn("w:num"))]
    assert len(num_ids) == len(set(num_ids)), num_ids
    for num in numbering.findall(qn("w:num")):
        assert _val(num, "w:abstractNumId") in set(anum_ids)

    style_ids = {s.get(qn("w:styleId")) for s in document.styles.element.findall(qn("w:style"))}
    for root in roots:
        used_nums = [e.get(qn("w:val")) for e in root.iter(qn("w:numId"))]
        assert set(used_nums) <= set(num_ids), set(used_nums) - set(num_ids)
        used_styles = {e.get(qn("w:val")) for tag in ("w:pStyle", "w:rStyle", "w:tblStyle") for e in root.iter(qn(tag))}
        assert used_styles <= style_ids, used_styles - style_ids


def _paragraphs_numbered(numbering: _Numbering, root) -> list[tuple[str, str | None, str]]:
    """(shown number, own numId, text) of each non-empty paragraph under ``root``."""
    out = []
    for p in root.iter(qn("w:p")):
        text = "".join(t.text or "" for t in p.iter(qn("w:t"))).strip()
        if text:
            out.append((numbering.next(p), _val(p, "w:pPr/w:numPr/w:numId"), text))
    return out


CELL_LISTS_GRID = """
+---------------------+---------------------+
| - {0} cell bul 1    | 1. {0} cell a1      |
| - {0} cell bul 2    | 2. {0} cell a2      |
+---------------------+---------------------+
| 1. {0} cell b1      | 1. {0} cell c1      |
| 2. {0} cell b2      | 2. {0} cell c2      |
+---------------------+---------------------+
"""

CELL_LISTS_MIXED = """
+-------------------------+-------------------------+
| {0} header left         | {0} header right        |
+=========================+=========================+
| {0} plain cell          | 1. {0} first 1          |
|                         | 2. {0} first 2          |
+-------------------------+-------------------------+
| - {0} two bul 1         | 1. {0} outer 1          |
| - {0} two bul 2         |     a. {0} inner a      |
|                         |     b. {0} inner b      |
| 1. {0} two num 1        | 2. {0} outer 2          |
| 2. {0} two num 2        |                         |
+-------------------------+-------------------------+

1. {0} body 1
2. {0} body 2
"""

CELL_LISTS_NUMBERED_FIRST = """
+---------------------+---------------------+
| 1. mn4 lead 1       | - mn4 side bul 1    |
| 2. mn4 lead 2       | - mn4 side bul 2    |
+---------------------+---------------------+
"""


def test_lists_in_table_cells(tmp_path):
    """Each list in a table cell gets its own numbering definition, without numbering plain cells."""
    files = {
        "00-main/a.md": "# Main\n" + CELL_LISTS_GRID.format("mn1"),
        "00-main/b.md": "# Second\n" + CELL_LISTS_MIXED.format("mn2"),
        "00-main/c.md": "# Third\n" + CELL_LISTS_NUMBERED_FIRST,
        "00-main/main.md": "# Fourth\n\n- mn3 text bul 1\n- mn3 text bul 2\n",
        "01-app/a.md": "# First\n" + CELL_LISTS_GRID.format("ap1") + "\n" + CELL_LISTS_MIXED.format("ap2"),
    }
    document = Document(_docx(tmp_path, files))
    _check_numbering_xml(document, document.element.body)

    rows = _paragraphs_numbered(_Numbering(document), document.element.body)
    by_text = {text: (shown, num_id) for shown, num_id, text in rows}

    for part in ("mn1", "ap1"):
        grid_lists = [
            (("*", f"{part} cell bul 1"), ("*", f"{part} cell bul 2")),
            (("1.", f"{part} cell a1"), ("2.", f"{part} cell a2")),
            (("1.", f"{part} cell b1"), ("2.", f"{part} cell b2")),
            (("1.", f"{part} cell c1"), ("2.", f"{part} cell c2")),
        ]
        list_num_ids = []
        for (exp1, txt1), (exp2, txt2) in grid_lists:
            (shown1, nid1), (shown2, nid2) = by_text[txt1], by_text[txt2]
            assert (shown1, shown2) == (exp1, exp2), (txt1, txt2)
            assert nid1 is not None and nid1 == nid2
            list_num_ids.append(nid1)
        assert len(set(list_num_ids)) == 4

    for part in ("mn2", "ap2"):
        for plain in ("header left", "header right", "plain cell"):
            assert by_text[f"{part} {plain}"] == ("", None), (part, plain)
        expected = [
            ("1.", "first 1"),
            ("2.", "first 2"),
            ("*", "two bul 1"),
            ("*", "two bul 2"),
            ("1.", "two num 1"),
            ("2.", "two num 2"),
            ("1.", "outer 1"),
            ("a.", "inner a"),
            ("b.", "inner b"),
            ("2.", "outer 2"),
            ("1.", "body 1"),
            ("2.", "body 2"),
        ]
        assert [(by_text[f"{part} {label}"][0], label) for _, label in expected] == expected
        outer_ids = {by_text[f"{part} outer 1"][1], by_text[f"{part} outer 2"][1]}
        inner_ids = {by_text[f"{part} inner a"][1], by_text[f"{part} inner b"][1]}
        assert len(outer_ids) == 1 and len(inner_ids) == 1 and outer_ids != inner_ids

    assert (by_text["mn4 lead 1"][0], by_text["mn4 lead 2"][0]) == ("1.", "2.")
    assert by_text["mn4 lead 1"][1] == by_text["mn4 lead 2"][1]
    assert (by_text["mn4 side bul 1"][0], by_text["mn4 side bul 2"][0]) == ("*", "*")
    assert by_text["mn3 text bul 1"][0] == "*" and by_text["mn3 text bul 2"][0] == "*"


FOOTNOTE_LISTS = """# {0} heading

Lead[^1] and second.[^2]

+------------------------+
| Cell with note.[^3]    |
+------------------------+

[^1]:
    {0} note intro.

    - {0} fn1 bul 1
    - {0} fn1 bul 2

    1. {0} fn1 num 1
    2. {0} fn1 num 2

[^2]:
    1. {0} fn2 top 1
        a. {0} fn2 sub a
        b. {0} fn2 sub b
    2. {0} fn2 top 2

[^3]:
    1. {0} fn3 cell 1
    2. {0} fn3 cell 2
"""


def test_lists_in_footnotes(tmp_path):
    """Lists in footnotes have their own numbering definitions in numbering.xml across main and appendix."""
    template = Document(MY_DOCX_TMPL)
    compact = template.styles.add_style("Compact", template.styles["Normal"].type)
    compact._element.set(qn("w:styleId"), "xCompact")
    template_path = tmp_path / "main_tmpl.docx"
    template.save(template_path)

    files = {
        "00-main/a.md": FOOTNOTE_LISTS.format("m1") + "\n1. m1 body 1\n2. m1 body 2\n",
        "00-main/b.md": FOOTNOTE_LISTS.format("m2"),
        "00-main/main.md": "# Plain\n\nText.\n",
        "01-app/a.md": FOOTNOTE_LISTS.format("ap"),
    }
    document = Document(_docx(tmp_path, files, main_tmpl=template_path))
    footnotes = parse_xml(document.part.rels.part_with_reltype(RT.FOOTNOTES).blob)
    _check_numbering_xml(document, document.element.body, footnotes)

    body_rows = _paragraphs_numbered(_Numbering(document), document.element.body)
    body_by_text = {text: (shown, num_id) for shown, num_id, text in body_rows}
    assert body_by_text["m1 body 1"][0] == "1." and body_by_text["m1 body 2"][0] == "2."
    assert body_by_text["Cell with note."][0] == ""

    note_rows = _paragraphs_numbered(_Numbering(document), footnotes)
    by_text = {text: (shown, num_id) for shown, num_id, text in note_rows}

    all_list_ids = [body_by_text["m1 body 1"][1]]
    for part in ("m1", "m2", "ap"):
        assert by_text[f"{part} note intro."] == ("", None)
        pairs = [
            (("*", f"{part} fn1 bul 1"), ("*", f"{part} fn1 bul 2")),
            (("1.", f"{part} fn1 num 1"), ("2.", f"{part} fn1 num 2")),
            (("1.", f"{part} fn2 top 1"), ("2.", f"{part} fn2 top 2")),
            (("a.", f"{part} fn2 sub a"), ("b.", f"{part} fn2 sub b")),
            (("1.", f"{part} fn3 cell 1"), ("2.", f"{part} fn3 cell 2")),
        ]
        for (exp1, txt1), (exp2, txt2) in pairs:
            (shown1, nid1), (shown2, nid2) = by_text[txt1], by_text[txt2]
            assert (shown1, shown2) == (exp1, exp2), (txt1, txt2)
            assert nid1 is not None and nid1 == nid2
            all_list_ids.append(nid1)

    assert len(set(all_list_ids)) == len(all_list_ids)
