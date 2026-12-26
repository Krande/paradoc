"""A picture that a filter writes beside the markdown while the document is prepared is in the output."""

import zipfile

import pytest

from paradoc import OneDoc

FILTERS = """
import pathlib

from PIL import Image

from paradoc.filters import Filter, FigureView, attr


def make(name, colour):
    path = pathlib.Path(__file__).parent / "00-main" / "images" / name
    path.parent.mkdir(exist_ok=True)
    Image.new("RGB", (4, 4), colour).save(path)


class _Picture(Filter):
    @attr
    def view(self):
        make("called.png", "red")
        return FigureView(image_path="images/called.png", caption="Made by a call")


make("imported.png", "blue")
picture = _Picture(name="picture")
"""
TEXT = "# A\n\n${ picture.view }\n\n![Made on import](images/imported.png){#fig:imported}\n"


@pytest.mark.parametrize("fmt", ["html", "docx", "odt"])
def test_a_picture_written_during_the_preparation_is_in_the_output(tmp_path, fmt):
    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    (src / "00-main" / "main.md").write_text(TEXT, encoding="utf-8")
    (src / "filters.py").write_text(FILTERS, encoding="utf-8")
    one = OneDoc(src, work_dir=tmp_path / "work")
    # Prepared once, as by get_ast.
    one._prep_compilation()
    one._perform_variable_substitution()
    for name in ("called.png", "imported.png"):
        assert (one.build_dir / "00-main" / "images" / name).is_file()
        assert (one.dist_dir / "images" / name).is_file()

    one.compile("out", export_format=fmt, update_docx_with_com=False)
    if fmt != "html":
        with zipfile.ZipFile(one.dist_dir / f"out.{fmt}") as z:
            pictures = [n for n in z.namelist() if n.endswith(".png") and "humbnail" not in n]
        assert len(pictures) == 2
