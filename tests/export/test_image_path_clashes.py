"""Two markdown files may use one relative path for two different images: each shows its own, in every format."""

import json
import pathlib
import re
import shutil
import urllib.parse
import urllib.request
import zipfile

import pandas as pd
import pypandoc
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_plot_data
from paradoc.docstore import LocalDocStore
from paradoc.exceptions import BuildFailed
from paradoc.io.ast.exporter import ASTExporter
from paradoc.io.pdf.chromium import ChromiumPdfExporter
from paradoc.io.pdf.config import PdfExportConfig

Image = pytest.importorskip("PIL.Image")

RED, BLUE, GREEN = (255, 0, 0), (0, 0, 255), (0, 128, 0)

FIGURE = "![Figure {n}](images/p.png){{#fig:{n}}}\n"
#: Forms of an image that no entry of ``OneDoc.figures`` stands for, or that a pattern for `![..](..)` misses.
OTHER_FORMS = """
Text ![Other [{n}]][ref-{n}] and a note.[^{n}]

<img src='images/p.png' class="x">

[ref-{n}]: images/p.png

[^{n}]: A note with ![Note {n}](./images/p.png)
"""

#: Forms pandoc reads as an image itself. Both files use the label ``pic``, and quote an image in code.
MARKDOWN_FORMS = """
![Plain {n}](images/p.png)

![Reference {n}][pic]

![pic]

![See [1] here {n}](images/p.png)

![Angle {n}](<./images/p.png>)

![Title {n}](images/p.png "A (title)"){{width=50%}}

![Encoded {n}](images/my%20p.png) and ![space {n}](<images/my p.png>)

- ![In a list {n}](images/p.png 'Title')

| A | B |
|---|---|
| ![Cell {n}](images/p.png) | ![Cell [{n}]][pic] |

A note.[^{n}]

`![code{n}](images/p.png)`

```
![block{n}](images/p.png)
```

[pic]: images/p.png

[^{n}]: With ![Note [{n}]](images/p.png)
"""


def _png(path, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 4), color).save(path)


def _doc(tmp_path, colors, body=FIGURE) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    for n, color in colors.items():
        if color:
            _png(main / n / "images" / "p.png", color)
        (main / n).mkdir(parents=True, exist_ok=True)
        (main / n / "text.md").write_text(f"# Chapter {n}\n\n" + body.format(n=n), encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


def _pixel(path):
    with Image.open(path) as im:
        return im.convert("RGB").getpixel((1, 1))


def _html_srcs(html):
    return re.findall(r"""<img\b[^>]*?\ssrc=["']([^"']+)["']""", html)


def _ast_srcs(node):
    if isinstance(node, dict):
        if node.get("t") == "Image":
            yield node["c"][2][0]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from _ast_srcs(item)


def _section_srcs(folder):
    files = sorted((folder / "sections").glob("*.json"))
    return [src for f in files for src in _ast_srcs(json.loads(f.read_text(encoding="utf-8")))]


def _bare(src):
    return src.split("?", 1)[0]


def _url_path(src):
    """The path a browser asks a web server for."""
    return urllib.parse.unquote(_bare(src))


def _html(one):
    one.compile("out", export_format="html")
    return _html_srcs((one.dist_dir / "out.html").read_text(encoding="utf-8")), lambda src: one.dist_dir / _url_path(
        src
    )


def _static(one):
    out = one.work_dir / "site"
    assert one.export_static(out)
    return _section_srcs(out), lambda src: out / _url_path(src)


def _served(one):
    one.compile("out", export_format="html")
    root = one.work_dir / "store"
    shutil.copytree(one.build_dir, root / "shared" / "out", dirs_exist_ok=True)
    store = LocalDocStore(root)

    def fetch(src):
        # What the reader asks for: the path under `files/`, which it does not repeat.
        data = store.get_file_bytes("out", _bare(src).removeprefix("files/"))
        assert data is not None, f"{src} is not served"
        path = one.work_dir / "fetched.png"
        path.write_bytes(data)
        return path

    return _section_srcs(one.build_dir / "static"), fetch


def _live(one, monkeypatch, embed_images):
    import base64

    sent = {}

    class Client:
        _ws = True

        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_complete_document(self, **kwargs):
            sent.update(kwargs)
            return True

    monkeypatch.setattr("paradoc.frontend.ws_client.WSClient", Client)
    monkeypatch.setattr("paradoc.frontend.ws_server.ensure_ws_server", lambda **_: True)
    monkeypatch.setattr("paradoc.frontend.http_server.ensure_http_server", lambda **_: True)
    handler = "paradoc.frontend.frontend_handler.FrontendHandler"
    monkeypatch.setattr(f"{handler}.ensure_frontend_ready", lambda self, **_: True)
    monkeypatch.setattr(f"{handler}.get_connected_frontends", lambda self: ["x"])
    one.send_to_frontend(embed_images=embed_images)

    # The reader keeps one store of images for the whole document.
    images = {k: v for section in sent["embedded_images"] or [] for k, v in section.items()}

    def fetch(src):
        if not embed_images:
            return one.dist_dir / _url_path(src)
        path = one.work_dir / "fetched.png"
        path.write_bytes(base64.b64decode(images[src.removeprefix("./")]["data"]))
        return path

    return list(_ast_srcs(sent["sections"])), fetch


def _chromium(one):
    one._prep_compilation()
    one._perform_variable_substitution()
    out = one.work_dir / "print"
    out.mkdir()
    config = PdfExportConfig(engine="chromium", figure_trim_whitespace=False)
    body, _ = ChromiumPdfExporter(one, config).build_html(out)
    # The page is printed from a file in `out`.
    return _html_srcs(body), lambda src: urllib.request.url2pathname(
        urllib.parse.urlparse(urllib.parse.urljoin((out / "x").as_uri(), src)).path
    )


def _odt(one):
    one.compile("out", export_format="odt")

    def fetch(name):
        with zipfile.ZipFile(one.dist_dir / "out.odt") as z:
            return z.extract(name, one.work_dir / "fetched")

    with zipfile.ZipFile(one.dist_dir / "out.odt") as z:
        content = z.read("content.xml").decode("utf-8")
    return re.findall(r'<draw:image\b[^>]*xlink:href="([^"]+)"', content), fetch


def _latex(one, monkeypatch):
    """The .tex file pandoc hands the PDF engine: needs no engine."""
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
    return paths, lambda path: re.sub(r"\\([%#&_])", r"\1", path)


ROUTES = {
    "html": lambda one, _: _html(one),
    "static": lambda one, _: _static(one),
    "served": lambda one, _: _served(one),
    "live": lambda one, mp: _live(one, mp, embed_images=True),
    "live-http": lambda one, mp: _live(one, mp, embed_images=False),
    "chromium": lambda one, _: _chromium(one),
    "odt": lambda one, _: _odt(one),
    "latex": _latex,
}


@pytest.fixture(params=ROUTES)
def shown(request, monkeypatch):
    """The images one route shows, in document order: ``shown(one) -> (srcs, their colours)``."""

    def run(one):
        srcs, fetch = ROUTES[request.param](one, monkeypatch)
        return srcs, [_pixel(fetch(src)) for src in srcs]

    run.route = request.param
    return run


def test_each_file_shows_its_own_image(tmp_path, shown):
    srcs, colors = shown(_doc(tmp_path, {"a": RED, "b": BLUE, "c": RED}))
    assert colors == [RED, BLUE, RED]
    if shown.route in ("odt", "latex"):  # a picture of each image in the ODT, absolute paths in the .tex
        return
    assert srcs[0] == srcs[2] != srcs[1], "the same content shares one file"
    if shown.route != "chromium":  # its sources are absolute
        assert _bare(srcs[0]) == "images/p.png"


@pytest.mark.parametrize("route", ["html", "chromium"])
def test_every_form_of_image_shows_its_own_file(tmp_path, route):
    srcs, fetch = ROUTES[route](_doc(tmp_path, {"a": RED, "b": BLUE}, OTHER_FORMS), None)
    assert [_pixel(fetch(src)) for src in srcs] == [RED, RED, BLUE, BLUE, RED, BLUE]  # the notes come last


@pytest.mark.parametrize("route", ["html", "chromium", "odt", "latex"])
def test_every_markdown_form_shows_its_own_file(tmp_path, monkeypatch, route):
    one = _doc(tmp_path, {"a": RED, "b": BLUE}, MARKDOWN_FORMS)
    for n, color in {"a": RED, "b": BLUE}.items():
        _png(one.main_dir / n / "images" / "my p.png", color)
    srcs, fetch = ROUTES[route](one, monkeypatch)
    if route == "html":
        srcs = [urllib.parse.unquote(src) for src in srcs]
    colors = [_pixel(fetch(src)) for src in srcs]
    if route in ("html", "chromium"):
        assert colors == [RED] * 11 + [BLUE] * 11 + [RED, BLUE]  # the notes come last
    else:
        assert colors == [RED] * 12 + [BLUE] * 12


@pytest.mark.parametrize("route", ["odt", "latex"])
def test_an_image_in_code_stays_as_written(tmp_path, monkeypatch, route):
    one = _doc(tmp_path, {"a": RED, "b": BLUE}, MARKDOWN_FORMS)
    for n, color in {"a": RED, "b": BLUE}.items():
        _png(one.main_dir / n / "images" / "my p.png", color)
    ROUTES[route](one, monkeypatch)
    if route == "odt":
        with zipfile.ZipFile(one.dist_dir / "out.odt") as z:
            text = z.read("content.xml").decode("utf-8")
    else:
        text = (one.dist_dir / "out.tex").read_text(encoding="utf-8")
    assert "paradoc-file" not in text
    for n in "ab":
        assert f"![block{n}](images/p.png)" in text
        assert re.search(rf"code{n}\W+\(images/p\.png\)", text)


@pytest.mark.parametrize("route", ["odt", "latex"])
@pytest.mark.parametrize("name", ["a#b.png", "a%b.png", "æ ø.png"])
def test_a_file_name_with_special_characters(tmp_path, monkeypatch, route, name):
    one = _doc(tmp_path, {"a": None, "b": None}, f"![Fig {{n}}](<images/{name}>)\n")
    for n, color in {"a": RED, "b": BLUE}.items():
        _png(one.main_dir / n / "images" / name, color)
    srcs, fetch = ROUTES[route](one, monkeypatch)
    assert [_pixel(fetch(src)) for src in srcs] == [RED, BLUE]


def test_an_image_above_its_markdown_file_shows_its_own_file(tmp_path, shown):
    main = tmp_path / "doc" / "00-main"
    for n, color in {"a": RED, "b": BLUE}.items():
        _png(main / n / "p.png", color)
        (main / n / "sub").mkdir()
        (main / n / "sub" / "text.md").write_text(f"# {n}\n\n![Fig {n}](../p.png){{#fig:{n}}}\n", encoding="utf-8")
    assert shown(OneDoc(tmp_path / "doc", work_dir=tmp_path / "work"))[1] == [RED, BLUE]


PLACES = {
    "table-cell": "| Head |\n|------|\n| ![x{n}](images/p.png) |\n",
    "table-caption": "| Head |\n|------|\n| cell |\n\n: Caption ![x{n}](images/p.png)\n",
    "link": "[![x{n}](images/p.png)](https://example.org)\n",
    "emphasis": "Text *slanted **bold ![x{n}](images/p.png)***\n",
    "quoted": 'Text "quoted ![x{n}](images/p.png)"\n',
    "heading": "## Heading ![x{n}](images/p.png)\n",
    "definition-term": "Term ![x{n}](images/p.png)\n\n:   Definition\n",
    "definition": "Term\n\n:   Definition ![x{n}](images/p.png)\n",
    "nested": "> - Term\n>\n>     :   [*![x{n}](images/p.png)*](https://example.org)\n",
}


@pytest.mark.parametrize("body", PLACES.values(), ids=PLACES)
def test_an_image_is_found_wherever_it_stands(tmp_path, shown, body):
    assert shown(_doc(tmp_path, {"a": RED, "b": BLUE}, body))[1] == [RED, BLUE]


@pytest.mark.parametrize("name", ["a b.png", "50% (é).png"], ids=["space", "other"])
@pytest.mark.parametrize("folder", ["images", "files"])
def test_an_image_whose_path_is_percent_encoded(tmp_path, shown, folder, name):
    body = f"![x{{n}}]({folder}/{urllib.parse.quote(name)})\n"
    one = _doc(tmp_path, {"a": None, "b": None}, body)
    for n, color in {"a": RED, "b": BLUE}.items():
        _png(tmp_path / "doc" / "00-main" / n / folder / name, color)
    assert shown(one)[1] == [RED, BLUE]


@pytest.mark.parametrize("folders", [("a", "b"), ("a", "a")], ids=["two-folders", "one-folder"])
def test_a_rendered_plot_and_an_image_of_the_same_name(tmp_path, shown, monkeypatch, folders):
    def write_images(fig, file, format, width, height):  # no browser needed
        for path in file:
            _png(pathlib.Path(path), GREEN)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    main = tmp_path / "doc" / "00-main"
    _png(main / folders[1] / "images" / "wave.png", BLUE)
    for i, text in enumerate(["${ wave }", "![Own](images/wave.png){#fig:own}"]):
        (main / folders[i]).mkdir(exist_ok=True)
        (main / folders[i] / f"text{i}.md").write_text(f"# Chapter {i}\n\n{text}\n", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    df = pd.DataFrame({"x": [0, 1], "y": [0, 1]})
    one.db_manager.add_plot(dataframe_to_plot_data(key="wave", df=df, plot_type="line", caption="Wave"))
    assert shown(one)[1] == [GREEN, BLUE]


def test_paths_stay_as_written_without_a_clash(tmp_path):
    main = tmp_path / "doc" / "00-main"
    _png(main / "a" / "images" / "p.png", RED)
    _png(main / "b" / "files" / "q.png", BLUE)
    (main / "a" / "text.md").write_text("# A\n\n![One](images/p.png){#fig:p}\n", encoding="utf-8")
    (main / "b" / "text.md").write_text("# B\n\n![Two](files/q.png){#fig:q}\n", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")

    srcs, fetch = _html(one)
    assert srcs == ["images/p.png", "files/q.png"]
    assert not list(one.work_dir.rglob("_images"))
    html = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    assert "<!--" not in html

    srcs, fetch = _static(one)
    assert [_bare(s) for s in srcs] == ["images/p.png", "files/q.png"]
    assert [_pixel(fetch(s)) for s in srcs] == [RED, BLUE]
    srcs, fetch = _served(one)
    assert [_bare(s) for s in srcs] == ["images/p.png", "files/q.png"]
    assert [_pixel(fetch(s)) for s in srcs] == [RED, BLUE]
    assert not list(one.work_dir.rglob("_images"))


def test_the_served_bundle_does_not_show_a_file_of_its_files_folder_instead(tmp_path):
    _png(tmp_path / "doc" / "files" / "images" / "p.png", GREEN)
    srcs, fetch = _served(_doc(tmp_path, {"a": RED}))
    assert [_pixel(fetch(s)) for s in srcs] == [RED]


@pytest.mark.parametrize("route", ["html", "static", "odt", "latex"])
def test_a_missing_image_is_reported(tmp_path, route, monkeypatch):
    messages = []
    monkeypatch.setattr("paradoc.config.logger.warning", lambda msg, *a, **k: messages.append(str(msg)))
    with pytest.raises(BuildFailed, match="images/p.png.*00-main/b/"):
        ROUTES[route](_doc(tmp_path, {"a": RED, "b": None}), monkeypatch)
    assert any("images/p.png" in m and str(pathlib.Path("00-main", "b")) in m for m in messages)


def test_an_image_taken_from_elsewhere_is_reported(tmp_path, monkeypatch):
    """`dist` holds the files of all chapters without the first folder: a hit there may be another's."""
    messages = []
    monkeypatch.setattr("paradoc.config.logger.warning", lambda msg, *a, **k: messages.append(str(msg)))
    one = _doc(tmp_path, {"a": None})
    _png(one.dist_dir / "images" / "p.png", RED)
    found = ASTExporter(one)._resolve_image({"source_dir": str(one.main_dir / "a")}, ("images/p.png",))
    assert found and any("images/p.png" in m for m in messages)


def test_an_appendix_after_a_file_without_a_last_newline_keeps_its_heading(tmp_path, monkeypatch):
    app = tmp_path / "doc" / "01-app"
    _doc(tmp_path, {"a": RED})
    for n in "xy":
        (app / n).mkdir(parents=True)
        (app / n / "text.md").write_text(f"# Appendix {n}\n\nLast line", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    _latex(one, monkeypatch)
    tex = (one.dist_dir / "out.tex").read_text(encoding="utf-8")
    assert "\\section{Appendix x}" in tex and "\\section{Appendix y}" in tex
