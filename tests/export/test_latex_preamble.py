"""The preamble of a LaTeX PDF holds paradoc's layout, the document's own header-includes and the definitions of
pandoc-crossref, without which a group of subfigures or a listing stops the PDF engine. A group of subfigures is
printed on the page, however large its pictures are."""

import json
import logging
import re
import shutil
import struct
import sys
import zlib

import pytest
from exported_content import norm, require_pdf_engine, squeezed

from paradoc import OneDoc
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.io.pdf.exporter import prepare_groups

needs_pandoc = pytest.mark.skipif(
    not (shutil.which("pandoc") and shutil.which("pandoc-crossref")), reason="needs pandoc"
)
needs_script_engine = pytest.mark.skipif(sys.platform == "win32", reason="the engine is a script")

MAIN = """# Chapter

See @fig:group, @fig:second and @lst:code.

<div id="fig:group">

![First part](a.png){#fig:first}

![Second part](b.png){#fig:second}

Whole group
</div>

```{#lst:code .python caption="Some code"}
x = 1
```
"""

APPENDIX = """# More

See @fig:other and @fig:right.

<div id="fig:other">
![Left part](a.png){#fig:left}
![Right part](b.png){#fig:right}

Other group
</div>
"""


def _png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = (b"\x00" + b"\x80" * width) * height
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        [chunk(b"IHDR", header), chunk(b"IDAT", zlib.compress(rows)), chunk(b"IEND", b"")]
    )


def _document(tmp_path, main: str, appendix: str | None = None, metadata: str | None = None, **options) -> OneDoc:
    source = tmp_path / "doc"
    for folder, text in (("00-main", main), ("01-app", appendix)):
        if text is not None:
            (source / folder).mkdir(parents=True)
            (source / folder / "text.md").write_text(text, encoding="utf-8")
            for name, size in (("a.png", (40, 20)), ("b.png", (60, 30))):
                (source / folder / name).write_bytes(_png(*size))
    if metadata is not None:
        (source / "metadata.yaml").write_text(metadata, encoding="utf-8")
    return OneDoc(source, work_dir=tmp_path / "work", **options)


def _latex(one: OneDoc, tmp_path, monkeypatch, **settings) -> str:
    """The LaTeX source of the PDF export, which an engine that only copies it is given."""
    copy = tmp_path / "given.tex"
    engine = tmp_path / "xelatex"
    engine.write_text(
        f"#!{sys.executable}\nimport shutil, sys\n"
        f"shutil.copy(next(a for a in sys.argv if a.endswith('.tex')), {str(copy)!r})\nsys.exit(1)\n",
        encoding="utf-8",
    )
    engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))
    with pytest.raises(RuntimeError, match="PDF engine xelatex failed"):
        one.compile("report", export_format="pdf", pdf_config=PdfExportConfig(**settings))
    return copy.read_text(encoding="utf-8")


def _pdf_text(one: OneDoc) -> str:
    pypdf = pytest.importorskip("pypdf")
    require_pdf_engine()
    one.compile("report", export_format="pdf")
    reader = pypdf.PdfReader(str(one.dist_dir / "report.pdf"))
    return norm(" ".join(page.extract_text() or "" for page in reader.pages))


@needs_pandoc
@pytest.mark.parametrize(
    "chapters, group, other, listing",
    [(True, "1.1", "A.1", "1.1"), (False, "1", "2", "1")],
    ids=["by-chapter", "running"],
)
def test_pdf_prints_groups_of_subfigures_and_listings(tmp_path, chapters, group, other, listing):
    text = _pdf_text(_document(tmp_path, MAIN, APPENDIX, chapter_numbering=chapters))
    for expected in [
        # As in HTML: the group by its number, one picture of it by the number and its letter.
        f"See Figure {group}, Figure {group} (b) and lst. {listing}.",
        "(a) First part",
        "(b) Second part",
        f"Figure {group}: Whole group",
        f"Listing {listing} Some code",
        f"See Figure {other} and Figure {other} (b).",
        "(a) Left part",
        "(b) Right part",
        f"Figure {other}: Other group",
    ]:
        assert squeezed(expected) in squeezed(text), (expected, text)


@needs_pandoc
def test_header_includes_take_effect_in_the_pdf(tmp_path):
    metadata = (
        "header-includes:\n"
        "  - '\\newcommand{\\ownword}{Replacement}'\n"
        "  - '\\renewcommand{\\thefigure}{Z\\arabic{figure}}'\n"
    )
    text = _pdf_text(_document(tmp_path, "# Chapter\n\nHere: \\ownword.\n\n![Alone](a.png){#fig:x}\n", None, metadata))
    assert squeezed("Here: Replacement.") in squeezed(text), text
    # The document's own number format, not paradoc's.
    assert squeezed("Figure Z1: Alone") in squeezed(text), text


OWN = "\\newcommand{\\ownword}{Replacement}"


@needs_pandoc
@needs_script_engine
@pytest.mark.parametrize(
    "front, metadata",
    [
        pytest.param("", f"header-includes: '{OWN}'\n", id="string"),
        pytest.param("", f"header-includes: |\n  {OWN}\n  \\relax\n", id="block"),
        pytest.param("", f"header-includes:\n  - '{OWN}'\n  - '\\relax'\n", id="list"),
        pytest.param(f"---\nheader-includes:\n  - {OWN}\n---\n\n", None, id="first-file"),
        pytest.param("", None, id="none"),
    ],
)
def test_preamble_has_the_layout_then_the_documents_lines(tmp_path, monkeypatch, front, metadata):
    one = _document(tmp_path, front + "# Chapter\n\nText.\n", None, metadata)
    latex = _latex(one, tmp_path, monkeypatch, figure_placement="tbp", figure_max_width=0.5, figure_max_height=0.3)
    preamble = latex[: latex.index("\\begin{document}")]

    parts = [
        "\\documentclass",
        "\\floatplacement{figure}{tbp}",
        "\\def\\maxwidth{\\ifdim\\Gin@nat@width>0.5\\linewidth",
        "\\def\\maxheight{\\ifdim\\Gin@nat@height>0.3\\textheight",
        "\\counterwithin{figure}{section}",
        *([OWN] if front or metadata else []),
        "\\newenvironment{pandoccrossrefsubfigures}",
    ]
    places = [preamble.find(part) for part in parts]
    assert -1 not in places and places == sorted(places), list(zip(parts, places))
    assert all(preamble.count(part) == 1 for part in parts[1:])
    assert "paradoc-pdf-layout" not in latex


@needs_pandoc
@needs_script_engine
def test_table_captions_keep_their_size_and_width(tmp_path, monkeypatch):
    latex = _latex(_document(tmp_path, "# Chapter\n\nText.\n"), tmp_path, monkeypatch, table_font_size="small")
    size = latex.index(
        "\\AddToHook{package/caption/after}{\\DeclareCaptionFont{tiny}{\\tiny}\\captionsetup[longtable]{font+=small,width=\\LTcapwidth}}"
    )
    assert size < latex.index("{\\usepackage{subcaption}}")  # which loads the caption package


@needs_pandoc
def test_a_fault_in_the_documents_header_includes_is_named(tmp_path):
    require_pdf_engine()
    one = _document(tmp_path, "# Chapter\n\nText.\n", None, "header-includes: '\\notdefinedhere'\n")
    with pytest.raises(RuntimeError) as info:
        one.compile("report", export_format="pdf")
    assert re.match(r"PDF engine \w+ failed: .*", str(info.value))
    assert "\\notdefinedhere" in str(info.value) or "Undefined control sequence" in str(info.value)


@needs_pandoc
@needs_script_engine
def test_titles_of_the_metadata_reach_the_latex_captions(tmp_path, monkeypatch):
    one = _document(tmp_path, "# Chapter\n\nText.\n", None, "figureTitle: Drawing\ntableTitle: Matrix\n")
    latex = _latex(one, tmp_path, monkeypatch)
    assert "\\renewcommand*\\figurename{Drawing}" in latex and "\\renewcommand*\\tablename{Matrix}" in latex


MARGIN = 72 / 2.54 * 2  # 2 cm, paradoc's default

#: Width and height in pixels, which print as points when nothing makes them smaller.
PICTURES = {"wide.png": (3000, 2400), "tall.png": (800, 2400), "small.png": (60, 40)}


def _group(rows: list[list[str]]) -> str:
    """A group with one paragraph for each row. An entry is a file's name, with attributes after a space."""
    lines, number = [], 0
    for row in rows:
        pictures = []
        for picture in row:
            number += 1
            name, _, attributes = picture.partition(" ")
            pictures.append(f"![Part{number}]({name}.png){{#fig:p{number} {attributes}}}")
        lines.append(" ".join(pictures))
    return '# Chapter\n\n## Section\n\n<div id="fig:group">\n\n' + "\n\n".join(lines) + "\n\nWhole group\n</div>\n"


def _printed(tmp_path, markdown: str, metadata: str | None = None, **settings):
    """Width and height of the pictures on each page, and the text. All lie between the margins of their page."""
    pypdf = pytest.importorskip("pypdf")
    require_pdf_engine()
    one = _document(tmp_path, markdown, None, metadata)
    for name, size in PICTURES.items():
        (one.source_dir / "00-main" / name).write_bytes(_png(*size))
    one.compile("report", export_format="pdf", pdf_config=PdfExportConfig(**settings))

    pages, texts = [], []
    for page in pypdf.PdfReader(str(one.dist_dir / "report.pdf")).pages:
        boxes, width, height = [], float(page.mediabox.width), float(page.mediabox.height)

        def picture(operator, operands, matrix, text_matrix, boxes=boxes):
            if operator == b"Do":
                boxes.append((matrix[4], matrix[5], matrix[4] + matrix[0], matrix[5] + matrix[3]))

        def text(piece, matrix, text_matrix, font, size, height=height):
            if MARGIN <= text_matrix[5] * matrix[3] + matrix[5] <= height - MARGIN:
                texts.append(piece)

        page.extract_text(visitor_operand_before=picture, visitor_text=text)
        for left, bottom, right, top in boxes:
            assert MARGIN - 1 <= left < right <= width - MARGIN + 1, (boxes, width, height)
            assert MARGIN - 1 <= bottom < top <= height - MARGIN + 1, (boxes, width, height)
        pages.append([(right - left, top - bottom) for left, bottom, right, top in boxes])
    return pages, squeezed("".join(texts))


def _printed_group(tmp_path, rows, **settings) -> list[list[tuple[float, float]]]:
    """The pictures of ``_printed()`` for a group, all of which are printed, as their captions are."""
    pages, printed = _printed(tmp_path, _group(rows), **settings)
    count = sum(len(row) for row in rows)
    assert sum(len(boxes) for boxes in pages) == count
    for caption in [*(f"Part{n}" for n in range(1, count + 1)), "Figure 1.1: Whole group"]:
        assert squeezed(caption) in printed, (caption, printed)
    return pages


@needs_pandoc
@pytest.mark.parametrize("placement", ["H", "tbp"])
@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([["wide"]] * 2, id="two"),
        pytest.param([["wide"]] * 3, id="three"),
        pytest.param([["tall"]] * 2, id="two-tall"),
        pytest.param([["tall", "tall"]], id="side-by-side"),
        pytest.param([["wide width=50%"] * 4], id="two-lines-in-a-paragraph"),
    ],
)
def test_a_group_of_large_pictures_is_on_one_page(tmp_path, caplog, rows, placement):
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        pages = _printed_group(tmp_path, rows, figure_placement=placement)
    (pictures,) = [boxes for boxes in pages if boxes]
    assert len({(round(w), round(h)) for w, h in pictures}) == 1  # smaller by one factor
    assert min(height for _, height in pictures) > 150
    assert "fig:group" not in caplog.text


@needs_pandoc
def test_the_pictures_of_a_group_keep_to_the_configured_size(tmp_path):
    settings = {"figure_max_width": 0.3, "figure_max_height": 0.35}
    ((wide, tall),) = [p for p in _printed_group(tmp_path, [["wide"], ["tall"]], **settings) if p]
    line, text = 595.28 - 2 * MARGIN, 841.89 - 2 * MARGIN  # of A4
    assert wide == pytest.approx((0.3 * line, 0.3 * line * 0.8), abs=1)
    assert tall == pytest.approx((0.35 * text / 3, 0.35 * text), abs=1)


@needs_pandoc
def test_pictures_of_a_group_that_fit_keep_their_size(tmp_path):
    rows = [["small"], ["small", "small"], ["wide width=5cm"], ["wide height=3cm", "small"]]
    ((first, second, third, width, height, last),) = [p for p in _printed_group(tmp_path, rows) if p]
    for size in (first, second, third, last):
        assert size == pytest.approx(PICTURES["small.png"], abs=1)
    cm = 72 / 2.54
    assert width == pytest.approx((5 * cm, 4 * cm), abs=1)
    assert height == pytest.approx((3.75 * cm, 3 * cm), abs=1)


@needs_pandoc
def test_a_group_too_high_to_read_on_one_page_runs_over_several_with_a_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        pages = _printed_group(tmp_path, [["wide"]] * 12)
    assert len([boxes for boxes in pages if boxes]) > 1
    assert min(height for boxes in pages for _, height in boxes) > 150
    (message,) = [r.getMessage() for r in caplog.records if "fig:group" in r.getMessage()]
    assert "12 rows" in message and "several pages" in message


@needs_pandoc
@pytest.mark.parametrize(
    "picture",
    ["![](wide.png){#fig:first width=5cm}", '<img src="wide.png" id="fig:first" width="5cm">'],
    ids=["no-caption", "img-tag"],
)
def test_a_length_as_width_holds_for_a_picture_in_a_paragraph(tmp_path, picture):
    pages, _ = _printed(tmp_path, f'# Chapter\n\n<div id="fig:group">\n\n{picture}\n\nWhole group\n</div>\n')
    assert pages == [[pytest.approx((5 * 72 / 2.54, 4 * 72 / 2.54), abs=1)]]


@needs_pandoc
def test_a_group_without_pictures_prints(tmp_path, caplog):
    content = "# Chapter\n\n" + "".join(
        f'<div id="fig:{name}">\n\n{body}\n\nCaption of {name}\n</div>\n\n'
        for name, body in (("text", "Only words."), ("raw", "```{=latex}\n\\rule{2cm}{1cm}\n```"))
    )
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        _, printed = _printed(tmp_path, content)
    for expected in ("Only words.", "Figure 1.1: Caption of text", "Figure 1.2: Caption of raw"):
        assert squeezed(expected) in printed, (expected, printed)
    assert "fig:text" not in caplog.text and "fig:raw" not in caplog.text


def _limits(rows: list[list[str]]) -> list[str]:
    """The LaTeX that begins the environment of a group whose rows hold pictures of these widths, in paragraphs."""
    group = [
        {"t": "Para", "c": [{"t": "Image", "c": [["", [], [["width", w]]], [], ["a.png", ""]]} for w in row]}
        for row in rows
    ]
    document = {"meta": {}, "blocks": [{"t": "Div", "c": [["fig:group", [], []], group]}]}
    blocks = json.loads(prepare_groups(json.dumps(document), PdfExportConfig()))["blocks"]
    return [block["c"][1] for block in blocks if block["t"] == "RawBlock"]


def test_every_paragraph_of_a_group_is_a_row_whatever_its_widths():
    three = _limits([["50%", "50%"]] * 3)
    assert three == ["\\begin{paradocsubfigures}{0.233}", "\\end{paradocsubfigures}"]
    assert _limits([["0%"], ["50%"], ["30%"]]) == three  # nor does a share of nothing join the row before
    assert _limits([["50%"] * 4, ["150%"]]) == three  # two lines, and one wider than the line


@needs_pandoc
def test_a_width_of_nothing_counts_as_none_in_a_paragraph(tmp_path):
    ((first, second),) = _printed_group(tmp_path, [["wide width=0%", "wide width=50%"]])
    assert first == pytest.approx(second, rel=0.05)


@needs_pandoc
def test_numbers_the_document_sets_itself_win(tmp_path):
    # figPrefix: pandoc-crossref's own "fig." has an "fi", which some fonts, such as Cambria on Windows, set as a
    # ligature that is read from the PDF as another character.
    metadata = (
        "figPrefix: Figure\n"
        "header-includes:\n"
        "  - '\\usepackage{subcaption}'\n"
        "  - '\\labelformat{subfigure}{\\thefigure/#1}'\n"
        "  - '\\AtBeginDocument{\\renewcommand{\\thecodelisting}{L\\arabic{codelisting}}}'\n"
    )
    text = _pdf_text(_document(tmp_path, MAIN, None, metadata))
    assert squeezed("Figure 1.1/b and lst. L1.") in squeezed(text), text
    assert squeezed("Listing L1 Some code") in squeezed(text), text
