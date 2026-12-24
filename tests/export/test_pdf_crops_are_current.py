"""The cropped copy of an image in a PDF is of the image as it is now, with the padding asked for."""

import os
import pathlib
import re
import urllib.request

import pytest

from paradoc import OneDoc
from paradoc.io.pdf.chromium import ChromiumPdfExporter, resolve_images
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.io.pdf.exporter import prepare_images

Image = pytest.importorskip("PIL.Image")

RED, GREEN = (255, 0, 0), (0, 255, 0)


def _latex(src, out, padding):
    main = src / "doc" / "00-main"
    main.mkdir(parents=True, exist_ok=True)
    (main / "main.md").write_text("![A](../../pic.png)\n", encoding="utf-8")
    one = OneDoc(main.parent, work_dir=src / "work")
    one.get_ast()
    text = prepare_images(one, out, PdfExportConfig(figure_trim_padding=padding))
    return pathlib.Path(urllib.request.url2pathname(re.search(r'"([^"]+/_pdf_images/[^"]+)"', text).group(1)))


def _chromium(src, out, padding):
    text, _ = resolve_images('<img src="pic.png">', [src], out / "_pdf_images", padding)
    return pathlib.Path(urllib.request.url2pathname(re.search(r'src="file://([^"]+)"', text).group(1)))


@pytest.fixture(params=[_latex, _chromium], ids=["latex", "chromium"])
def crop(request, tmp_path):
    """Crop ``pic.png`` as the PDF route does and return the picture it prints."""

    def run(padding=0.0):
        path = request.param(tmp_path, tmp_path / "out", padding)
        assert path.parent.name == "_pdf_images"
        with Image.open(path) as im:
            return im.convert("RGB")

    return run


def _draw(tmp_path, colour):
    """A 20x20 block in an empty picture; every colour gives the same file size and time."""
    im = Image.new("RGB", (200, 100), "white")
    im.paste(colour, (90, 40, 110, 60))
    im.save(tmp_path / "pic.png", compress_level=0)
    os.utime(tmp_path / "pic.png", (1_600_000_000, 1_600_000_000))


def test_a_changed_image_is_cropped_again(tmp_path, crop):
    sizes = set()
    for colour in (RED, GREEN):
        _draw(tmp_path, colour)
        sizes.add((tmp_path / "pic.png").stat().st_size)
        assert crop().getpixel((10, 10)) == colour
    assert len(sizes) == 1


def test_a_changed_padding_is_cropped_again(tmp_path, crop):
    _draw(tmp_path, RED)
    assert crop(0.0).size == (20, 20)
    assert crop(0.5).size == (40, 40)


def test_an_interrupted_crop_leaves_no_picture_to_reuse(tmp_path, crop, monkeypatch):
    _draw(tmp_path, RED)

    def interrupted(self, path, *args, **kwargs):
        pathlib.Path(path).write_bytes(b"half a picture")
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(Image.Image, "save", interrupted)
        with pytest.raises(OSError, match="disk full"):
            crop()
    assert crop().getpixel((10, 10)) == RED


def test_an_unchanged_image_is_not_cropped_again(tmp_path, crop, monkeypatch):
    _draw(tmp_path, RED)
    crop()
    monkeypatch.setattr(Image.Image, "save", lambda *a, **k: pytest.fail("cropped again"))
    assert crop().getpixel((10, 10)) == RED


def test_the_crops_of_an_earlier_build_are_removed(tmp_path):
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text("# A\n\n![A](pic.png)\n", encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    for colour in (RED, GREEN):
        _draw(main, colour)
        one.get_ast()
        body, _ = ChromiumPdfExporter(one).build_html(one.dist_dir)
        (crop,) = (one.dist_dir / "_pdf_images").iterdir()
        assert crop.name in body
        with Image.open(crop) as im:
            assert im.convert("RGB").getpixel((10, 10)) == colour
