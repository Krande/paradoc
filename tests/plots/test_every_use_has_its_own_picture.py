"""Every printed plot shows its own picture, whatever the other plots and images of the document are called."""

import json
import re
import unicodedata
import urllib.parse
import zipfile

import plotly.graph_objects as go
import pytest

from paradoc import OneDoc
from paradoc.db import PlotData
from paradoc.exceptions import BuildFailed
from paradoc.filters import FigureView, Filter, attr

Image = pytest.importorskip("PIL.Image")

COLOURS = {"case": (255, 0, 0), "case_1": (0, 0, 255), "other": (0, 128, 0)}
OWN = (255, 255, 0)
HIDDEN = "(no_caption=True)"


@pytest.fixture(autouse=True)
def rendered(monkeypatch):
    """Paint a figure's background colour instead of starting a browser; the list of what was painted."""
    calls = []

    def write_images(fig, file, format, width, height):
        for one, path, w, h in zip(fig, file, width, height):
            calls.append(one.layout.paper_bgcolor)
            Image.new("RGB", (w, h), one.layout.paper_bgcolor).save(path)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    monkeypatch.setattr(go.Figure, "write_image", lambda *args, **kwargs: pytest.fail("not rendered in the batch"))
    return calls


def _document(tmp_path, *files, plots=("case", "case_1"), folders=False) -> OneDoc:
    """A document of ``files``; ``plots`` are the keys of the stored plots, in the order of ``COLOURS``."""
    for i, text in enumerate(files):
        folder = tmp_path / "doc" / "00-main" / (str(i) if folders else "")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{i}.md").write_text(f"# Chapter {i}\n\n{text}\n", encoding="utf-8")
    one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
    for key, colour in zip(plots, COLOURS.values()):
        figure = {"data": [], "layout": {"paper_bgcolor": "rgb{}".format(colour)}}
        data = PlotData(key=key, plot_type="plotly", data=figure, caption=f"Plot {key}", width=40, height=30)
        one.db_manager.add_plot(data)
    return one


def _colour(file):
    with Image.open(file) as im:
        return im.convert("RGB").getpixel((1, 1))


def _files(one) -> list:
    """The picture file of each image in the built markdown, in order."""
    return [
        md.build_file.parent / path
        for md in one.md_files_main
        for path in re.findall(r"!\[[^\]]*\]\(([^)]*)\)", md.read_built_file())
    ]


def _one_file_each(files) -> bool:
    """Whether no two are one file: on a disk that ignores case, in one folder for all, or with ``%20`` decoded."""
    names = {unicodedata.normalize("NFC", urllib.parse.unquote(f.name)).casefold() for f in files}
    return len(names) == len(files)


def _own_picture(tmp_path, name):
    folder = tmp_path / "doc" / "00-main" / "images"
    folder.mkdir(parents=True)
    Image.new("RGB", (40, 30), OWN).save(folder / name)


ORDERS = pytest.mark.parametrize(
    "uses",
    [
        ["case_1", "case", f"case{HIDDEN}"],
        ["case", f"case{HIDDEN}", "case_1"],
        ["case", "case", f"case_1{HIDDEN}"],
        [f"case_1{HIDDEN}", "case", "case"],
    ],
    ids=["plot-first", "repeat-first", "labelled-repeat-first", "labelled-repeat-last"],
)
PLACES = pytest.mark.parametrize(
    "split, folders", [(0, False), (2, False), (2, True)], ids=["1-file", "2", "2-folders"]
)


def _parts(uses, split):
    text = [f"${{ {use} }}" for use in uses]
    return ["\n\n".join(part) for part in (text[:split], text[split:]) if part]


@ORDERS
@PLACES
@pytest.mark.parametrize("form", ["new", "legacy", "filter"])
def test_a_repeat_leaves_the_picture_of_another_plot(tmp_path, uses, split, folders, form):
    parts = _parts(uses, split)
    if form == "legacy":
        parts = [re.sub(r"\$\{ (\w+)(\(.*?\))? \}", _legacy, part) for part in parts]
    if form == "filter":
        parts = [re.sub(r"\$\{ (\w+)(\(.*?\))? \}", _filter_call, part) for part in parts]
    one = _document(tmp_path, *parts, folders=folders)
    one.add_filter(Views(name="views"))
    one.get_ast()
    files = _files(one)
    assert [_colour(f) for f in files] == [COLOURS[use.removesuffix(HIDDEN)] for use in uses]
    assert _one_file_each(files)


def _legacy(m):
    return f"{{{{__{m[1]}__}}}}" + ("{plt:nocaption}" if m[2] else "")


def _filter_call(m):
    return f"${{ views.view(key='{m[1]}', hidden={bool(m[2])}) }}"


class Views(Filter):
    @attr
    def view(self, key, hidden=False):
        return FigureView(plot_key=key, display_kwargs={"no_caption": True} if hidden else {})

    @attr
    def own(self):
        return FigureView(image_path="images/case_1.png", caption="From a filter")


@pytest.mark.parametrize("order", [1, -1], ids=["plot-first", "repeat-first"])
@pytest.mark.parametrize(
    "case, case_1, uses",
    [
        ("case", "Case", ["Case", "case"]),
        ("case", "CASE_1", ["CASE_1", f"case{HIDDEN}", "case"]),
        ("caf\u00e9", "cafe\u0301", ["cafe\u0301", "caf\u00e9"]),
        ("a b", "a%20b", ["a%20b", "a b"]),
    ],
    ids=["case", "case-of-a-repeat", "composed", "encoded"],
)
def test_names_that_are_one_file_on_some_disks(tmp_path, order, case, case_1, uses):
    text = "\n\n".join(_legacy(re.fullmatch(r"([^(]+)(\(.*\))?", use)) for use in uses[::order])
    one = _document(tmp_path, text, plots=[case, case_1])
    one.get_ast()
    files = _files(one)
    colours = {case: COLOURS["case"], case_1: COLOURS["case_1"]}
    assert [_colour(f) for f in files] == [colours[use.removesuffix(HIDDEN)] for use in uses[::order]]
    assert _one_file_each(files)


@pytest.mark.parametrize("name", ["case_1.png", "Case_1.png"])
@pytest.mark.parametrize("shown_by", ["![Own](images/NAME)", "${ block }", "{{block}}", "${ views.own }"])
def test_a_repeat_leaves_a_picture_of_the_source_folder(tmp_path, name, shown_by):
    if name != "case_1.png" and "views" in shown_by:
        pytest.skip("the filter names the other file")
    _own_picture(tmp_path, name)
    text = f"${{ case }}\n\n${{ case }}\n\n{shown_by.replace('NAME', name)}"
    one = _document(tmp_path, text, plots=["case"])
    one.variables["block"] = f"![Own](images/{name})"
    one.add_filter(Views(name="views"))
    one.get_ast()
    files = _files(one)
    assert [_colour(f) for f in files] == [COLOURS["case"], COLOURS["case"], OWN]
    assert _one_file_each(files)


def test_names_without_a_clash_stay(tmp_path):
    _own_picture(tmp_path, "case_1.png")  # not shown
    one = _document(tmp_path, f"${{ case }}\n\n${{ case{HIDDEN} }}\n\n${{ other }}\n\n${{ case }}", plots=COLOURS)
    one.get_ast()
    assert [f.name for f in _files(one)] == ["case.png", "case_1.png", "other.png", "case_2.png"]


def test_a_second_build_renders_nothing_and_keeps_the_names(tmp_path, rendered):
    one = _document(tmp_path, *_parts(["case", f"case{HIDDEN}", "case_1"], 0))
    one.get_ast()
    files = _files(one)
    one.get_ast()
    assert _files(one) == files
    assert len(rendered) == 2


def _html(one):
    one.compile("out", export_format="html")
    text = (one.dist_dir / "out.html").read_text(encoding="utf-8")
    return [_colour(one.dist_dir / urllib.parse.unquote(src)) for src in re.findall(r'<img[^>]*? src="([^"]+)"', text)]


def _odt(one):
    one.compile("out", export_format="odt")
    with zipfile.ZipFile(one.dist_dir / "out.odt") as z:
        hrefs = re.findall(r'<draw:image[^>]*? xlink:href="([^"]+)"', z.read("content.xml").decode("utf-8"))
        return [_colour(z.open(href)) for href in hrefs]


def _docx(one):
    one.compile("out", export_format="docx", update_docx_with_com=False)
    with zipfile.ZipFile(one.dist_dir / "out.docx") as z:
        rels = z.read("word/_rels/document.xml.rels").decode("utf-8")
        targets = {
            re.search(r'\bId="([^"]+)"', rel)[1]: re.search(r'\bTarget="([^"]+)"', rel)[1]
            for rel in re.findall(r"<Relationship [^>]*>", rels)
        }
        blips = re.findall(r'<a:blip [^>]*?r:embed="([^"]+)"', z.read("word/document.xml").decode("utf-8"))
        return [_colour(z.open(f"word/{targets[blip]}")) for blip in blips]


def _sections(folder):
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted((folder / "sections").glob("*.json"))]


def _sources(node):
    if isinstance(node, dict):
        if node.get("t") == "Image":
            yield node["c"][2][0].split("?")[0]
        node = list(node.values())
    if isinstance(node, list):
        for item in node:
            yield from _sources(item)


def _reader(one):
    site = one.work_dir / "site"
    assert one.export_static(site, include_frontend=False)
    plots = json.loads((site / "plots.json").read_text(encoding="utf-8"))
    for key, plot in plots.items():
        assert plot["figure"]["layout"]["paper_bgcolor"] == "rgb{}".format(COLOURS[key])
    return [_colour(site / urllib.parse.unquote(src)) for src in _sources(_sections(site))]


@pytest.mark.parametrize("export", [_html, _docx, _odt, _reader])
@ORDERS
def test_each_format_shows_every_plot_its_picture(tmp_path, export, uses):
    one = _document(tmp_path, *_parts(uses, 2))
    assert export(one) == [COLOURS[use.removesuffix(HIDDEN)] for use in uses]


@pytest.mark.parametrize("export", [_html, _docx, _odt, _reader])
@pytest.mark.parametrize("repeat", ["case", f"case{HIDDEN}"], ids=["labelled", "no-caption"])
def test_a_repeat_whose_picture_is_not_there_fails_the_build(tmp_path, monkeypatch, export, repeat):
    one = _document(tmp_path, "\n\n".join(f"${{ {use} }}" for use in ["case", repeat, "case_1"]))
    lost = []

    def remove_the_picture_of_the_repeat():
        name = _files(one)[1].name
        lost.append(f"images/{name}")
        for folder in (one.build_dir, one.dist_dir):
            (folder / "00-main" / "images" / name).unlink()

    monkeypatch.setattr(one, "_remove_unused_plots", remove_the_picture_of_the_repeat)
    with pytest.raises(BuildFailed) as info:
        export(one)
    assert [(e.kind, e.name) for e in info.value.errors] == [("image", lost[0])]


@pytest.mark.parametrize("export", [_html, _docx, _odt, _reader])
def test_a_repeat_with_a_lost_reference_in_its_options_fails_the_build(tmp_path, export):
    one = _document(tmp_path, "${ case }\n\n{{__case__}}{plt:width:${ lost }}\n\n${ case }\n\n${ case_1 }")
    with pytest.raises(BuildFailed) as info:
        export(one)
    assert [(e.kind, e.name) for e in info.value.errors] == [("reference", "${ lost }")]
    assert [_colour(f) for f in _files(one)] == [COLOURS["case"], COLOURS["case"], COLOURS["case_1"]]
