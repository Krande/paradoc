"""An image that an output cannot show fails the build, once the output is written."""

import os
import shutil
import zipfile

import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.exceptions import BuildFailed
from paradoc.io.pdf.chromium import ChromiumPdfExporter

FORMATS = ["html", "docx", "odt"]


def _doc(tmp_path, texts: dict[str, str], images: tuple[str, ...] = ()) -> OneDoc:
    src = tmp_path / "doc"
    (src / "00-main").mkdir(parents=True)
    for name, text in texts.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text, encoding="utf-8")
    for n, name in enumerate(images):
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), (n * 40, 0, 0)).save(src / name)
    return OneDoc(src, work_dir=tmp_path / "work")


def _errors(build) -> list:
    try:
        build()
    except BuildFailed as exc:
        return exc.errors
    return []


def _compile(one, fmt) -> list:
    errors = _errors(lambda: one.compile("out", export_format=fmt, update_docx_with_com=False))
    assert (one.dist_dir / f"out.{fmt}").is_file()
    return errors


def _export(one, tmp_path) -> list:
    errors = _errors(lambda: one.export_static(tmp_path / "site", include_frontend=False))
    assert (tmp_path / "site" / "manifest.json").is_file()
    return errors


@pytest.mark.parametrize("fmt", [*FORMATS, "static"])
@pytest.mark.parametrize(
    "text",
    [
        "![Lost](images/lost.png)",
        "Text ![Lost](images/lost.png){width=50%} text.",
        "| a |\n|---|\n| ![Lost](images/lost.png) |",
        "*[![Lost](images/lost.png)](https://example.com)*",
        "![Lost](images/lost.png)\n\nAnd again:\n\n![Lost too](./images/../images/lost.png)",
    ],
    ids=["figure", "inline", "table", "link", "twice"],
)
def test_a_missing_image_fails_the_build(tmp_path, text, fmt):
    other = "# B\n\n![There](images/there.png)\n"
    one = _doc(tmp_path, {"00-main/a.md": f"# A\n\n{text}\n", "00-main/b.md": other}, ("00-main/images/there.png",))

    errors = _export(one, tmp_path) if fmt == "static" else _compile(one, fmt)

    assert errors[0].kind == "image" and errors[0].name == "images/lost.png"
    assert "00-main/a.md" in errors[0].message and "\n" not in errors[0].describe()
    assert len(errors) == 1


@pytest.mark.parametrize("fmt", [*FORMATS, "static"])
@pytest.mark.parametrize(
    "text",
    [
        "![Remote](https://localhost:9/no.png)",
        "![Remote](//localhost:9/no.png)",
        "![Data](data:image/gif;base64,R0lGODlhAQABAAAAACwAAAAAAQABAAA=)",
        "`![Code](images/lost.png)`",
        "```\n![Code](images/lost.png)\n```",
        "<!-- ![Comment](images/lost.png) -->",
        '<!-- <img src="images/lost.png"> -->',
        '`<img src="images/lost.png">`',
        "[//]: # (![Comment](images/lost.png))",
        "<!-- if shown -->\n![Dropped](images/lost.png)\n<!-- endif -->",
        "![There](images/there.png)",
        "![There](<images/with space.png>)",
        "![There](images/with%20space.png)",
    ],
)
def test_an_image_that_is_shown_or_not_meant_to_be_does_not_fail(tmp_path, text, fmt):
    images = ("00-main/images/there.png", "00-main/images/with space.png")
    one = _doc(tmp_path, {"00-main/a.md": f"# A\n\n{text}\n\n![Lost](really_lost.png)\n"}, images)
    one.variables["shown"] = False

    errors = _export(one, tmp_path) if fmt == "static" else _compile(one, fmt)
    assert [e.name for e in errors] == ["really_lost.png"]


def test_an_image_found_beside_another_file_only_fails_the_output_that_lacks_it(tmp_path):
    """The web reader and the HTML look further than beside the markdown file; pandoc's DOCX does not."""
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n![There](pic.png)\n"}, ("01-app/pic.png",))

    assert _export(one, tmp_path) == []
    assert _compile(one, "html") == []
    assert (one.dist_dir / "pic.png").is_file()

    errors = _compile(one, "docx")
    with zipfile.ZipFile(one.dist_dir / "out.docx") as docx:
        assert not any(n.startswith("word/media/") for n in docx.namelist())
    assert [e.name for e in errors] == ["pic.png"]


def test_one_error_for_each_file_that_shows_it(tmp_path):
    text = "# A\n\n![Lost {}](lost.png)\n"
    texts = {"00-main/a.md": text.format(1), "00-main/x/b.md": text.format(2), "01-app/c.md": text.format(3)}
    one = _doc(tmp_path, texts, ("00-main/x/lost.png",))
    messages = [e.message.split(",")[0] for e in _compile(one, "odt")]
    assert messages == ["shown in 00-main/a.md", "shown in 01-app/c.md"]


def test_a_reference_in_an_image_path_is_one_error(tmp_path):
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n![Lost](${nme}.png)\n"})
    assert [(e.kind, e.name) for e in _compile(one, "docx")] == [("reference", "${nme}")]


def test_the_browser_pdf_reports_what_it_does_not_find(tmp_path):
    text = "# A\n\n![Lost](lost.png)\n\n![There](pic.png)\n"
    one = _doc(tmp_path, {"00-main/a.md": text}, ("pic.png",))
    one._prep_compilation()
    one._perform_variable_substitution()
    ChromiumPdfExporter(one).build_html(tmp_path / "out")
    assert [(e.kind, e.name) for e in one.build_errors] == [("image", "lost.png")]


@pytest.mark.skipif(os.name == "nt" or not shutil.which("pandoc"), reason="a shell script stands for the engine")
def test_the_latex_pdf_reports_what_it_does_not_find(tmp_path, monkeypatch):
    engine = tmp_path / "tectonic"  # pandoc only drives engines it knows by name
    engine.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = --outdir ] && out=$2; shift; done\n'
        'cat > /dev/null\necho "%PDF-1.4 made up" > "$out/texput.pdf"\n'
    )
    engine.chmod(0o755)
    monkeypatch.setenv("PARADOC_PDF_ENGINE", str(engine))
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n![Lost](lost.png)\n\n![There](pic.png)\n"}, ("00-main/pic.png",))
    assert [(e.kind, e.name) for e in _compile(one, "pdf")] == [("image", "lost.png")]


def test_an_image_that_several_formats_lack_is_one_error(tmp_path):
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n![Lost](./images/my%20lost.png?v=1)\n"})
    found = [str(e.describe()) for fmt in FORMATS for e in _compile(one, fmt)] + [
        str(e.describe()) for e in _export(one, tmp_path)
    ]
    assert len(found) == 4 and len(set(found)) == 1
    assert "'images/my lost.png'" in found[0]


def test_errors_of_an_earlier_build_go_when_a_build_cannot_start(tmp_path):
    one = _doc(tmp_path, {"00-main/a.md": "# A\n\n![Lost](lost.png)\n"})
    assert len(_compile(one, "html")) == 1
    with pytest.raises(FileNotFoundError):
        one.compile("out", export_format="html", metadata_file=tmp_path / "none.yaml")
    assert one.build_errors == []


def test_a_path_with_a_query_is_found_in_all_but_the_docx(tmp_path):
    text = "# A\n\n![There](images/there.png?v=1)\n"
    one = _doc(tmp_path, {"00-main/a.md": text}, ("00-main/images/there.png",))
    assert [_compile(one, "html"), _compile(one, "odt"), _export(one, tmp_path)] == [[], [], []]
    assert (tmp_path / "site" / "images" / "there.png").is_file()
    assert [e.name for e in _compile(one, "docx")] == ["images/there.png?v=1"]
