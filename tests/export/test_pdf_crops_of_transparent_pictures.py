"""A picture with a transparent background is cropped for a PDF to what a white page shows of it."""

import hashlib
import io
import pathlib
import shutil
import struct
import sys
import zlib

import numpy as np
import pytest
from exported_content import chromium_available

from paradoc import OneDoc
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.io.pdf.exporter import cropped_image, trim_whitespace

Image = pytest.importorskip("PIL.Image")

SIZE = (300, 200)
BAR = (20, 10, 280, 14)  # near the top, wider than the box
BOX = (100, 80, 200, 120)
BAR_AND_BOX = (20, 10, 280, 120)
BLACK, WHITE, RED = (0, 0, 0), (255, 255, 255), (255, 0, 0)
CLEAR = (0, 0, 0, 0)  # transparent, stored as black


def _rgba(background=CLEAR, bar=(*BLACK, 255), box=(*RED, 255)):
    im = Image.new("RGBA", SIZE, background)
    im.paste(bar, BAR)
    im.paste(box, BOX)
    return im


def _la():
    im = Image.new("LA", SIZE, (0, 0))
    im.paste((0, 255), BAR)
    im.paste((90, 255), BOX)
    return im


def _palette():
    """Index 0 is the background, 1 the bar, 2 the box; 0 and 1 are both black."""
    im = Image.new("P", SIZE, 0)
    im.putpalette([*BLACK, *BLACK, *RED])
    im.paste(1, BAR)
    im.paste(2, BOX)
    return im


def _keyed(mode, background, bar, box):
    im = Image.new(mode, SIZE, background)
    im.paste(bar, BAR)
    im.paste(box, BOX)
    return im


# The picture, how its transparency is saved, and its mode when read.
KINDS = {
    "rgba": (_rgba, {}, "RGBA"),
    "la": (_la, {}, "LA"),
    "palette, one index": (_palette, {"transparency": 0}, "P"),
    "palette, a list": (_palette, {"transparency": bytes([0, 200, 255])}, "P"),
}


def _trim(tmp_path, im, padding=0.0, **save):
    src, dest = tmp_path / "pic.png", tmp_path / "crop.png"
    im.save(src, **save)
    if not trim_whitespace(src, dest, padding):
        assert not dest.exists()
        return None
    with Image.open(dest) as crop:
        crop.load()
        return crop


def _on_white(im):
    im = im.convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", im.size, "white"), im).convert("RGB")


@pytest.mark.parametrize("kind", KINDS)
def test_black_ink_on_a_transparent_background_is_kept(tmp_path, kind):
    draw, save, mode = KINDS[kind]
    crop = _trim(tmp_path, draw(), **save)
    assert crop.size == (260, 110)
    # The crop is cut from the picture itself: same mode, same transparency, same pixels.
    assert crop.mode == mode
    with Image.open(tmp_path / "pic.png") as src:
        assert crop.info.get("transparency") == src.info.get("transparency")
        assert crop.convert("RGBA").tobytes() == src.convert("RGBA").crop(BAR_AND_BOX).tobytes()
    assert crop.convert("RGBA").getpixel((0, 50))[3] == 0


@pytest.mark.parametrize(
    "mode, key, bar, box",
    [("RGB", BLACK, WHITE, RED), ("L", 0, 255, 90)],
    ids=["rgb", "l"],
)
def test_a_transparent_colour_is_background(tmp_path, mode, key, bar, box):
    """With black as the transparent colour, white ink shows as little as the background on a white page."""
    crop = _trim(tmp_path, _keyed(mode, key, bar, box), transparency=key)
    assert crop.size == (100, 40)
    assert crop.mode == mode and crop.info["transparency"] == key


@pytest.mark.parametrize("mode, key, ink", [("RGB", RED, BLACK), ("L", 90, 0)], ids=["rgb", "l"])
def test_ink_beside_a_transparent_colour_is_kept_where_the_corner_is_opaque(tmp_path, mode, key, ink):
    """An opaque white margin around an area of the transparent colour, which looks the same on the page."""
    white = WHITE if mode == "RGB" else 255
    im = Image.new(mode, SIZE, white)
    im.paste(key, (5, 5, 295, 195))
    im.paste(ink, BAR)
    crop = _trim(tmp_path, im, transparency=key)
    assert crop.size == (260, 4)


def test_half_transparent_ink_is_kept(tmp_path):
    assert _trim(tmp_path, _rgba(bar=(*BLACK, 40))).size == (260, 110)


def test_white_ink_is_background_on_a_white_page(tmp_path):
    assert _trim(tmp_path, _rgba(bar=(*WHITE, 255))).size == (100, 40)


@pytest.mark.parametrize("ink", [(*WHITE, 255), CLEAR], ids=["white ink", "empty"])
def test_a_picture_that_shows_nothing_stays_as_it_is(tmp_path, ink):
    assert _trim(tmp_path, _rgba(bar=ink, box=ink)) is None
    assert cropped_image(tmp_path / "pic.png", tmp_path / "crops", 0.04) == tmp_path / "pic.png"
    assert list((tmp_path / "crops").iterdir()) == []


def test_an_opaque_corner_gives_the_background_of_a_picture_with_transparency(tmp_path):
    """A dark margin is cropped by its colour, and a transparent hole in it, white on the page, is content."""
    im = Image.new("RGBA", SIZE, (30, 30, 30, 255))
    im.paste((30, 30, 30, 0), BAR)
    im.paste((*RED, 255), BOX)
    assert _trim(tmp_path, im).size == (260, 110)


@pytest.mark.parametrize("mode", ["RGB", "L", "P", "1"])
@pytest.mark.parametrize("background, ink", [("white", "black"), ("black", "white")])
def test_a_picture_without_transparency_is_cropped_by_its_corner_colour(tmp_path, mode, background, ink):
    im = Image.new("RGB", SIZE, background)
    im.paste(ink, BAR)
    im.paste(ink, BOX)
    im = im.convert(mode)
    crop = _trim(tmp_path, im)
    expected = io.BytesIO()
    with Image.open(tmp_path / "pic.png") as src:
        src.crop(BAR_AND_BOX).save(expected, "PNG")
    assert (tmp_path / "crop.png").read_bytes() == expected.getvalue()
    assert crop.size == (260, 110)


def _save_16_bit(path, background, bar, box, key=None):
    """Write a PNG of 16 bits a channel, grey or RGB as the colours are. Pillow can't write the RGB kind, and
    not every version the grey one with a transparent colour."""
    values = np.empty((SIZE[1], SIZE[0], np.size(background)), dtype=">u2")
    values[:] = background
    for colour, (x0, y0, x1, y1) in ((bar, BAR), (box, BOX)):
        values[y0:y1, x0:x1] = colour

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", *SIZE, 16, 0 if np.size(background) == 1 else 2, 0, 0, 0))
        + (chunk(b"tRNS", np.array(key, dtype=">u2").tobytes()) if key is not None else b"")
        + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + row.tobytes() for row in values)))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    "background, key, bar, box",
    [
        (0, 0, 10000, 100),
        (0, 0, 100, 10000),
        (0, 0, 10000, 20000),
        (65535, 65535, 10000, 100),
        (65535, None, 10000, 100),
        (65535, None, 65000, 100),
        (0, 0, 65000, 100),
        (300, 300, 299, 301),
        (20000, None, 10000, 65535),
    ],
)
def test_16_bit_grey_ink_is_kept(tmp_path, background, key, bar, box):
    src, dest = tmp_path / "pic.png", tmp_path / "crop.png"
    _save_16_bit(src, background, bar, box, key)
    assert trim_whitespace(src, dest, 0.0)
    x0, y0, x1, y1 = BAR_AND_BOX
    with Image.open(src) as im, Image.open(dest) as crop:
        assert crop.size == (260, 110)
        assert crop.mode == im.mode and crop.info.get("transparency") == key
        assert np.array_equal(np.asarray(crop), np.asarray(im)[y0:y1, x0:x1])


def test_16_bit_white_ink_on_a_transparent_background_is_background(tmp_path):
    src, dest = tmp_path / "pic.png", tmp_path / "crop.png"
    _save_16_bit(src, 0, 65535, 10000, key=0)
    assert trim_whitespace(src, dest, 0.0)
    with Image.open(dest) as crop:
        assert crop.size == (100, 40)
    _save_16_bit(src, 0, 65535, 65535, key=0)
    assert not trim_whitespace(src, dest, 0.0)


def test_16_bit_rgb_is_cropped_only_without_a_transparent_colour(tmp_path):
    """Pillow reads the bar as (5, 5, 5), which it would take for the transparent colour."""
    src, dest = tmp_path / "pic.png", tmp_path / "crop.png"
    colours = (65535,) * 3, (0x0500,) * 3, (40000, 0, 0)
    _save_16_bit(src, *colours, key=(5, 5, 5))
    assert not trim_whitespace(src, dest, 0.0)
    _save_16_bit(src, *colours)
    assert trim_whitespace(src, dest, 0.0)
    with Image.open(dest) as crop:
        assert crop.size == (260, 110)


def test_a_crop_named_by_picture_and_padding_only_is_not_used(tmp_path):
    """That is how earlier versions named their crops, which may lack ink."""
    src, crops = tmp_path / "pic.png", tmp_path / "crops"
    _rgba().save(src)
    crops.mkdir()
    name = hashlib.sha256(b"0.04|" + src.read_bytes()).hexdigest()[:16]
    _rgba().crop(BOX).save(crops / f"{name}.png")
    with Image.open(cropped_image(src, crops, 0.04)) as crop:
        assert crop.size == (280, 130)


def _document(tmp_path):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    _rgba().save(main / "pic.png")
    (main / "main.md").write_text("# A\n\n![A picture](pic.png)\n", encoding="utf-8")
    return OneDoc(main.parent, work_dir=tmp_path / "work")


@pytest.mark.skipif(sys.platform == "win32", reason="the engine is a script")
@pytest.mark.skipif(not (shutil.which("pandoc") and shutil.which("pandoc-crossref")), reason="needs pandoc")
def test_the_latex_engine_gets_the_whole_picture(tmp_path, monkeypatch):
    """The engine keeps the picture its .tex file includes instead of setting the file; pandoc calls it by a
    relative path beside that file or an absolute one."""
    given = tmp_path / "given"
    given.mkdir()
    engine = tmp_path / "xelatex"
    engine.write_text(
        f"""#!{sys.executable}
import pathlib, re, shutil, sys
tex = pathlib.Path(next(a for a in sys.argv if a.endswith(".tex")))
for name in re.findall(r"includegraphics\\[[^\\]]*\\]{{([^}}]+)}}", tex.read_text(encoding="utf-8")):
    shutil.copy(tex.parent / name, {str(given)!r})
sys.exit(1)
""",
        encoding="utf-8",
    )
    engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))
    with pytest.raises(RuntimeError, match="PDF engine xelatex failed"):
        _document(tmp_path).compile("report", export_format="pdf", pdf_config=PdfExportConfig(engine="latex"))

    (picture,) = given.iterdir()
    with Image.open(picture) as im:
        assert im.size == (280, 130)


@pytest.mark.skipif(not chromium_available(), reason="needs Playwright and a Chromium build")
def test_the_printed_pdf_has_the_whole_picture(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    one = _document(tmp_path)
    one.compile("report", export_format="pdf", pdf_config=PdfExportConfig(engine="chromium"))

    reader = pypdf.PdfReader(str(pathlib.Path(one.dist_dir) / "report.pdf"))
    (picture,) = [i.image for page in reader.pages for i in page.images]
    assert picture.size == (280, 130)
    shown = _on_white(picture)
    assert shown.getpixel((140, 12)) == BLACK and shown.getpixel((140, 90)) == RED
