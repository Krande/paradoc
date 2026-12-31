"""Links and pictures in footnotes: every id in word/footnotes.xml leads to its own target."""

import io
import re
import struct
import zipfile
import zlib

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn

from paradoc import OneDoc

RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"


def _png(shade: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 4, 4, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + bytes([shade]) * 4) * 4)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


PICTURES = {"one.png": _png(10), "two.png": _png(200)}


class _Docx:
    def __init__(self, path):
        self.path = path
        with zipfile.ZipFile(path) as z:
            self.files = {name: z.read(name) for name in z.namelist()}
        self.notes = parse_xml(self.files["word/footnotes.xml"])
        self.body = parse_xml(self.files["word/document.xml"])
        rels = self.files.get("word/_rels/footnotes.xml.rels", b"<none/>")
        self.rels = {r.get("Id"): r.get("Target") for r in parse_xml(rels).iter(RELS)}

    def notes_in_order(self):
        """(text, link addresses, bytes of the pictures) of each note, in the order the text refers to them."""
        by_id = {note.get(qn("w:id")): note for note in self.notes}
        result = []
        for reference in self.body.iter(qn("w:footnoteReference")):
            note = by_id[reference.get(qn("w:id"))]
            links = [self.rels[e.get(qn("r:id"))] for e in note.iter(qn("w:hyperlink")) if e.get(qn("r:id"))]
            pictures = [self.files["word/" + self.rels[e.get(qn("r:embed"))]] for e in note.iter(qn("a:blip"))]
            result.append(("".join(t.text for t in note.iter(qn("w:t"))).strip(), links, pictures))
        return result


@pytest.fixture
def export(tmp_path):
    def _export(files: dict[str, str]) -> _Docx:
        for name, text in files.items():
            path = tmp_path / "doc" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            for picture, data in PICTURES.items():
                (path.parent / picture).write_bytes(data)
        one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
        one.compile("doc", export_format="docx", update_docx_with_com=False)
        return _Docx(one.dist_dir / "doc.docx")

    return _export


FILES = {
    "00-main/1.md": (
        "# One\n\n[Text](https://text.example) ![p1](one.png) and.[^1] More.[^2]\n\n"
        "[^1]: First [a](https://a.example) ![p2](one.png)\n\n[^2]: Second ![p3](two.png) [b](https://b.example)\n"
    ),
    "00-main/2.md": "# Two\n\nText.[^1]\n\n[^1]: Third [c](https://c.example?x=1&y=2) ![p4](two.png)\n",
    "01-app/1.md": (
        "# Three\n\nText.[^1] More.[^2]\n\n"
        "[^1]: Fourth ![p5](one.png) [a](https://a.example)\n\n[^2]: Fifth [d](https://d.example)\n"
    ),
}
ONE, TWO = PICTURES.values()
NOTES = [
    ("First a", ["https://a.example"], [ONE]),
    ("Second  b", ["https://b.example"], [TWO]),
    ("Third c", ["https://c.example?x=1&y=2"], [TWO]),
    ("Fourth  a", ["https://a.example"], [ONE]),
    ("Fifth d", ["https://d.example"], []),
]


@pytest.mark.parametrize("names, count", [(["00-main/1.md"], 2), (list(FILES)[:2], 3), (list(FILES), 5)])
def test_links_and_pictures_in_footnotes(export, names, count):
    docx = export({name: FILES[name] for name in names})

    assert docx.notes_in_order() == NOTES[:count]
    used = re.findall(rb'\br:(?:id|embed|link)="([^"]+)"', docx.files["word/footnotes.xml"])
    assert {rid.decode() for rid in used} == set(docx.rels)
    # A picture is stored once, however often the text and the notes show it.
    media = [data for name, data in docx.files.items() if name.startswith("word/media/")]
    assert sorted(media) == sorted(PICTURES.values())


def test_the_file_opens_again_with_its_pictures(export):
    docx = export(FILES)

    copy = io.BytesIO()
    Document(str(docx.path)).save(copy)
    assert _Docx(copy).notes_in_order() == NOTES


def test_ids_are_unique_over_text_and_footnotes(export):
    text = (
        "# {0}\n\n[mark]{{#a{0}}} ![p{0}](one.png) See [@sec:late].[^1] More.[^2]\n\n"
        "[^1]: [mark]{{#b{0}}} ![q{0}](one.png)\n\n[^2]: [mark]{{#c{0}}} ![r{0}](two.png)\n"
    )
    late = "# Late {#sec:late}\n\nText.\n"
    docx = export({"00-main/1.md": text.format("M"), "00-main/2.md": late, "01-app/1.md": text.format("N")})

    roots = (docx.body, docx.notes)
    for tag, attribute in (("w:bookmarkStart", "w:id"), ("wp:docPr", None), ("pic:cNvPr", None)):
        found = [e.get(qn(attribute) if attribute else "id") for root in roots for e in root.iter(qn(tag))]
        assert len(found) >= 6 and len(set(found)) == len(found), tag
    # Each bookmark in a note still ends.
    for note in docx.notes:
        starts, ends = ([e.get(qn("w:id")) for e in note.iter(qn(f"w:bookmark{x}"))] for x in ("Start", "End"))
        assert starts == ends
