"""The figure of a CAD file with a ready-made ``.glb`` in a PDF: its picture, or why there is none."""

import pytest
from exported_content import (
    chromium_available,
    read_pdf,
    require_pdf_engine,
    same_picture,
    squeezed,
)
from PIL import Image

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.figure_sources import write_model_record
from paradoc.io.pdf.config import PdfExportConfig

FIGURE = """# Model

<!-- paradoc:figure
figure_source: cad_model_file
figure_title: Box
source_inp: files/my_box.stp
-->

The last line.
"""


@pytest.fixture(params=["latex", "chromium"])
def config(request):
    pytest.importorskip("pypdf")
    if request.param == "latex":
        require_pdf_engine()
        return None
    if not chromium_available():
        pytest.skip("needs Playwright and a Chromium build")
    return PdfExportConfig(engine="chromium")


@pytest.fixture
def source(tmp_path):
    """The source of the document's figure, with its ``.glb``, ``.png`` and record."""
    source = tmp_path / "doc" / "files" / "my_box.stp"
    source.parent.mkdir(parents=True)
    (tmp_path / "doc" / "00-main").mkdir()
    (tmp_path / "doc" / "00-main" / "a.md").write_text(FIGURE, encoding="utf-8")
    source.write_bytes(b"source")
    source.with_suffix(".glb").write_bytes(b"model")
    picture = Image.new("RGB", (80, 60), "white")  # white margins, which the export may crop
    picture.paste("red", (10, 10, 40, 50))
    picture.paste("blue", (40, 10, 70, 50))
    picture.save(source.with_suffix(".png"))
    write_model_record(source)
    return source


def _doc(source):
    return OneDoc(source.parents[1], work_dir=source.parents[2] / "work")


def test_the_picture_of_a_recorded_model_is_printed(source, config):
    one = _doc(source)
    one.compile("doc", export_format="pdf", pdf_config=config)
    pdf = read_pdf(one.dist_dir / "doc.pdf")
    (picture,) = pdf.pictures
    assert same_picture(picture, source.with_suffix(".png"))
    assert "Box" in pdf.text and "buildfailed" not in pdf.text


def test_a_model_that_does_not_match_its_record_is_named_in_the_pdf(source, config):
    source.write_bytes(b"another source")
    one = _doc(source)
    with pytest.raises(BuildFailed) as info:
        one.compile("doc", export_format="pdf", pdf_config=config)
    (error,) = info.value.errors
    assert "my_box.stp has changed" in error.message
    pdf = read_pdf(one.dist_dir / "doc.pdf")
    assert pdf.pictures == []
    text = pdf.text.replace("\u2010", "-")  # how some fonts give the hyphen back
    assert squeezed("[paradoc build error]") in text
    assert squeezed(error.message.replace("`", "'")) in text
    assert squeezed("The last line.") in text
