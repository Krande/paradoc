"""No image is written outside the output folder, whatever its path in the markdown, and each is still shown. Nor is
the style sheet."""

import json
import logging
import os
import pathlib
import re
import urllib.parse
import urllib.request
import zipfile

import pandas as pd
import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_plot_data
from paradoc.exceptions import BuildFailed
from paradoc.io.pdf.chromium import ChromiumPdfExporter
from paradoc.io.pdf.config import PdfExportConfig
from paradoc.utils import ImageNames

Image = pytest.importorskip("PIL.Image")

RED, BLUE, GREEN = (255, 0, 0), (0, 0, 255), (0, 128, 0)


def _png(path, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 4), color).save(path)


def _pixel(path):
    with Image.open(path) as im:
        return im.convert("RGB").getpixel((1, 1))


def _doc(tmp_path, files) -> OneDoc:
    """A document of ``files``, its work directory two folders below ``tmp_path``."""
    for name, text in files.items():
        file = tmp_path / "doc" / "00-main" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "out" / "work")


def _link(link, target):
    link.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("links can't be made here")


def _beside(one, folder):
    """Every file outside ``folder`` and the build's own folders, with its content."""
    own = [folder, one.build_dir, one.dist_dir, one.work_dir / "fetched", one.work_dir / ".paradoc_cache"]
    root = one.work_dir.parent.parent
    files = [p for p in root.rglob("*") if p.is_file() and not any(o in p.parents for o in own)]
    return {p: p.read_bytes() for p in files if p.parent != one.work_dir or p.suffix == ".png"}


def _pages(srcs, folder):
    """The files that a page in ``folder`` shows, all in that folder."""
    files = [folder / urllib.parse.unquote(src.split("?")[0]) for src in srcs]
    assert all(".." not in f.parts and f.resolve().is_relative_to(folder.resolve()) for f in files), srcs
    return files


def _html(one, monkeypatch):
    one.compile("out", export_format="html")
    text = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    return _pages(re.findall(r'<img\b[^>]*?\ssrc="([^"]+)"', text), one.dist_dir)


def _ast_srcs(node):
    if isinstance(node, dict):
        if node.get("t") == "Image":
            yield node["c"][2][0]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from _ast_srcs(item)


def _static(one, monkeypatch):
    site = one.work_dir / "site"
    assert one.export_static(site, include_frontend=False)
    sections = sorted((site / "sections").glob("*.json"))
    return _pages([s for f in sections for s in _ast_srcs(json.loads(f.read_text(encoding="utf-8")))], site)


def _chromium(one, monkeypatch):
    one._prep_compilation()
    one._perform_variable_substitution()
    config = PdfExportConfig(engine="chromium", figure_trim_whitespace=False)
    body, _ = ChromiumPdfExporter(one, config).build_html(one.dist_dir)
    srcs = re.findall(r'<img\b[^>]*?\ssrc="([^"]+)"', body)
    return [pathlib.Path(urllib.request.url2pathname(urllib.parse.urlparse(src).path)) for src in srcs]


def _latex(one, monkeypatch):
    """The images of the .tex file that the PDF engine gets: needs no engine."""
    convert, tex = pypandoc.convert_text, one.dist_dir / "out.tex"

    def to_tex(source, to, **kwargs):
        if to == "pdf":
            to, kwargs["outputfile"] = "latex", str(tex)
        return convert(source, to, **kwargs)

    with monkeypatch.context() as m:
        m.setattr("paradoc.io.pdf.exporter.resolve_pdf_engine", lambda: "xelatex")
        m.setattr("paradoc.io.pdf.exporter.pypandoc.convert_text", to_tex)
        one.compile("out", export_format="pdf")
    paths = re.findall(r"\\includegraphics(?:\[.*?\])?\{([^{}]+)\}", tex.read_text(encoding="utf-8"), re.S)
    return [pathlib.Path(re.sub(r"\\([%#&_])", r"\1", path)) for path in paths]


def _packed(one, export_format, document, pattern, prefix=""):
    one.compile("out", export_format=export_format)
    with zipfile.ZipFile(one.dist_dir / f"out.{export_format}") as z:
        names = re.findall(pattern, z.read(document).decode("utf-8"))
        if export_format == "docx":
            rels = z.read("word/_rels/document.xml.rels").decode("utf-8")
            targets = {
                re.search(r'\bId="([^"]+)"', r)[1]: re.search(r'\bTarget="([^"]+)"', r)[1]
                for r in re.findall(r"<Relationship\b[^>]*>", rels)
            }
            names = [targets[name] for name in names]
        return [pathlib.Path(z.extract(prefix + name, one.work_dir / "fetched")) for name in names]


ROUTES = {
    "html": _html,
    "static": _static,
    "chromium": _chromium,
    "latex": _latex,
    "odt": lambda one, _: _packed(one, "odt", "content.xml", r'<draw:image\b[^>]*xlink:href="([^"]+)"'),
    "docx": lambda one, _: _packed(one, "docx", "word/document.xml", r'<a:blip\b[^>]*r:embed="([^"]+)"', "word/"),
}


@pytest.fixture(params=ROUTES)
def shown(request, monkeypatch):
    """The colours of the images one format shows; fails if a file outside its output folder is not as before."""

    def run(one):
        folder = one.work_dir / "site" if request.param == "static" else one.dist_dir
        before = _beside(one, folder)
        colors = [_pixel(file) for file in ROUTES[request.param](one, monkeypatch)]
        assert _beside(one, folder) == before
        return colors

    run.route = request.param
    return run


def test_an_image_above_its_folder_leaves_the_files_there_alone(tmp_path, shown):
    one = _doc(
        tmp_path,
        {
            "a.md": "# A\n\n![One](../p.png){#fig:one}\n",
            "sub/b.md": "# B\n\n![Two](../p.png){#fig:two}\n\n![Three](../../q.png){#fig:three}\n",
        },
    )
    _png(tmp_path / "doc" / "p.png", RED)
    _png(tmp_path / "doc" / "00-main" / "p.png", BLUE)
    _png(tmp_path / "doc" / "q.png", RED)
    for folder in (one.work_dir, one.work_dir.parent):
        _png(folder / "p.png", GREEN)  # in the way
    assert shown(one) == [RED, BLUE, RED]


@pytest.mark.parametrize("in_the_way", [GREEN, RED], ids=["other-content", "same-content"])
def test_a_percent_encoded_path_does_not_lead_outside(tmp_path, shown, in_the_way):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](%2e%2e/p.png){#fig:one}\n"})
    _png(tmp_path / "doc" / "p.png", RED)
    _png(one.work_dir / "p.png", in_the_way)
    assert shown(one) == [RED]


def test_a_path_that_leaves_and_comes_back(tmp_path, shown):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](../../doc/p.png){#fig:one}\n"})
    _png(tmp_path / "doc" / "p.png", RED)
    _png(one.work_dir.parent / "doc" / "p.png", GREEN)
    if shown.route == "docx":
        pytest.skip("pandoc looks for it beside the built file only, and the missing image is reported")
    assert shown(one) == [RED]


def test_an_image_with_an_absolute_path_is_copied_into_the_folder(tmp_path, shown):
    _png(tmp_path / "pictures" / "p.png", RED)
    path = (tmp_path / "pictures" / "p.png").as_posix()
    assert shown(_doc(tmp_path, {"a.md": f"# A\n\n![One]({path}){{#fig:one}}\n"})) == [RED]


def test_an_absolute_path_without_a_file_is_reported_and_stays_as_written(tmp_path):
    one = _doc(tmp_path, {"a.md": '# A\n\n<img src="/no-such-folder/p.png">\n\n<img src="//cdn.invalid/p.png">\n'})
    with pytest.raises(BuildFailed):
        one.compile("out", export_format="html")
    assert [(e.kind, e.name) for e in one.build_errors] == [("image", "/no-such-folder/p.png")]  # not the URL
    text = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    assert '"/no-such-folder/p.png"' in text and '"//cdn.invalid/p.png"' in text


def test_a_link_in_the_output_folder_is_not_followed_outside(tmp_path, shown):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](images/p.png){#fig:one}\n\n![Two](images/q.png){#fig:two}\n"})
    _png(tmp_path / "doc" / "00-main" / "images" / "p.png", RED)
    _png(tmp_path / "doc" / "00-main" / "images" / "q.png", BLUE)
    _png(tmp_path / "shared" / "p.png", GREEN)
    for folder in (one.dist_dir, one.work_dir / "site"):
        _link(folder / "images", tmp_path / "shared")
    assert shown(one) == [RED, BLUE]


def test_a_rendered_plot_does_not_follow_a_link_outside(tmp_path, shown, monkeypatch):
    def write_images(fig, file, format, width, height):  # no browser needed
        for path in file:
            _png(pathlib.Path(path), RED)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    one = _doc(tmp_path, {"a.md": "# A\n\n${ wave }\n"})
    df = pd.DataFrame({"x": [0, 1], "y": [0, 1]})
    one.db_manager.add_plot(dataframe_to_plot_data(key="wave", df=df, plot_type="line", caption="Wave"))
    _png(tmp_path / "shared" / "wave.png", GREEN)
    _link(one.dist_dir / "00-main" / "images", tmp_path / "shared")
    assert shown(one) == [RED]


@pytest.mark.parametrize("route", ["html", "chromium", "latex", "odt"])
def test_a_link_in_place_of_the_folder_for_such_images_is_an_error(tmp_path, monkeypatch, route):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](../p.png){#fig:one}\n"})
    _png(tmp_path / "doc" / "p.png", RED)
    _link(one.dist_dir / "_images", tmp_path / "shared")
    with pytest.raises(OSError, match="leads out of the output folder"):
        ROUTES[route](one, monkeypatch)
    assert not os.listdir(tmp_path / "shared")


@pytest.mark.parametrize("route", ["chromium", "latex"])
def test_crops_are_not_written_or_deleted_through_a_link(tmp_path, monkeypatch, route):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](p.png){#fig:one}\n"})
    _png(tmp_path / "doc" / "00-main" / "p.png", RED)
    _png(tmp_path / "shared" / "other.png", GREEN)
    _link(one.dist_dir / "_pdf_images", tmp_path / "shared")
    if route == "chromium":
        one._prep_compilation()
        one._perform_variable_substitution()
        config = PdfExportConfig(engine="chromium", figure_trim_whitespace=True)
        with pytest.raises(OSError, match="leads out of the output folder"):
            ChromiumPdfExporter(one, config).build_html(one.dist_dir)
    else:
        with pytest.raises(OSError, match="leads out of the output folder"):
            _latex(one, monkeypatch)
    assert os.listdir(tmp_path / "shared") == ["other.png"]


@pytest.mark.parametrize("path", ["..\\p.png", "images\\..\\..\\p.png", "\\p.png"])
def test_a_path_with_backslashes_that_leaves_gets_a_name_in_the_folder(tmp_path, path):
    _png(tmp_path / "p.png", RED)
    assert re.fullmatch(r"_images/[0-9a-f]{8}-p\.png", ImageNames().name(path, tmp_path / "p.png"))


@pytest.mark.parametrize("own", [True, False], ids=["own", "default"])
def test_the_style_sheet_does_not_follow_a_link_outside(tmp_path, caplog, own):
    one = _doc(tmp_path, {"a.md": "# A\n\nText.\n"})
    if own:
        (tmp_path / "doc" / "style.css").write_text("p { color: red }", encoding="utf-8")
    outside = tmp_path / "other.css"
    outside.write_text("p { color: green }", encoding="utf-8")
    one.dist_dir.mkdir(parents=True, exist_ok=True)
    try:
        (one.dist_dir / "style.css").symlink_to(outside)
    except OSError:
        pytest.skip("links can't be made here")
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        one.compile("out", export_format="html")
    assert outside.read_text(encoding="utf-8") == "p { color: green }"
    assert "Text." in (one.dist_dir / "out.html").read_text(encoding="utf-8")
    assert len([r for r in caplog.records if '"style.css" is not copied' in r.getMessage()]) == 1


def test_images_inside_keep_their_path(tmp_path):
    one = _doc(tmp_path, {"a.md": "# A\n\n![One](images/p.png){#fig:one}\n\n![Two](./a..b/q.png){#fig:two}\n"})
    _png(tmp_path / "doc" / "00-main" / "images" / "p.png", RED)
    _png(tmp_path / "doc" / "00-main" / "a..b" / "q.png", BLUE)
    one.compile("out", export_format="html")
    text = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    assert re.findall(r'<img\b[^>]*?\ssrc="([^"]+)"', text) == ["images/p.png", "./a..b/q.png"]
    assert not (one.dist_dir / "_images").exists()
