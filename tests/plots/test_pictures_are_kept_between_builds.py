"""A plot's picture is drawn again when something that decides it changed, and only then."""

import json
import os
import pathlib
import re
import shutil
import time

import pandas as pd
import plotly.io as pio
import pytest
from PIL import Image

from paradoc import OneDoc, plot_cache
from paradoc.db import DbManager, PlotData, dataframe_to_table_data

COLOURS = {"a": "red", "b": "green", "c": "blue"}
MAP = {"data": [{"type": "scattergeo", "lon": [1], "lat": [2]}], "layout": {}}
LINKED = {"data": [], "layout": {"images": [{"source": "https://localhost/a.png"}]}}
MATHS = {"data": [], "layout": {"title": {"text": "$x^2$"}}}


@pytest.fixture
def drawn(monkeypatch):
    """The keys of the plots drawn, by a painter in place of the browser."""
    calls = []
    real = OneDoc._render_plots

    def render(self, plots, batch=True):
        calls.extend(plot[0].key for plot in plots)
        real(self, plots, batch)

    def write_images(fig, file, format, width, height):
        for one, path, w, h in zip(fig, file, width, height):
            Image.new("RGB", (w, h), one.layout.paper_bgcolor or "white").save(path)

    monkeypatch.setattr(OneDoc, "_render_plots", render)
    monkeypatch.setattr("plotly.io.write_images", write_images)
    return calls


class Source:
    def __init__(self, folder: pathlib.Path):
        self.folder, self.work = folder, folder.parent / "work"
        self.main = folder / "00-main" / "main.md"
        self.main.parent.mkdir(parents=True)
        self.figures = {key: _figure(colour) for key, colour in COLOURS.items()}
        self.store()
        self.show(*COLOURS)

    def store(self, cell="1"):
        """Write the source's database anew."""
        (self.folder / "data.db").unlink(missing_ok=True)
        with DbManager(self.folder / "data.db") as db:
            db.add_table(dataframe_to_table_data("t", pd.DataFrame({"x": [cell]}), "T"))
            for key, figure in self.figures.items():
                plot = PlotData(key=key, plot_type="plotly", data=figure, caption=key, width=120, height=80)
                db.add_plot(plot)

    def show(self, *keys, options=""):
        text = "\n\n".join(f"{{{{__{key}__}}}}{options}" for key in keys)
        self.main.write_text(f"# A\n\n{{{{__t__}}}}\n\n{text}\n", encoding="utf-8")

    def build(self, work=None, export=False):
        """What was built: the text and the pictures, or those of an HTML export."""
        one = OneDoc(self.folder, work_dir=work or self.work)
        if export:
            one.compile("out", export_format="html")
        else:
            one.get_ast()
        one.db_manager.close()
        folder = one.dist_dir if export else one.build_dir
        text = folder / "out.html" if export else folder / "00-main" / "main.md"
        files = [text, *sorted((folder / "00-main" / "images").glob("*.png"))]
        return {path.name: path.read_bytes() for path in files}

    @property
    def pictures(self) -> pathlib.Path:
        return self.work / ".paradoc_cache" / "rendered_plots"


def _figure(colour):
    return {"data": [{"type": "scatter", "x": [1, 2], "y": [3, 4]}], "layout": {"paper_bgcolor": colour}}


@pytest.fixture
def source(tmp_path):
    return Source(tmp_path / "doc")


def _age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_a_change_of_the_database_beside_the_plots_draws_nothing(source, drawn):
    source.build()
    drawn.clear()
    source.store(cell="2")
    changed = source.build()
    assert drawn == []
    assert re.search(rb"\|\s*2\s*\|", changed["main.md"])


def test_a_build_that_shows_one_plot_leaves_the_pictures_of_the_others(source, drawn):
    first = source.build()
    drawn.clear()
    source.show("a")
    source.build()
    source.show(*COLOURS)
    assert source.build() == first
    assert drawn == []


def test_a_changed_plot_or_size_is_drawn(source, drawn):
    source.build()
    drawn.clear()
    source.figures["b"] = _figure("black")
    source.store()
    source.build()
    assert drawn == ["b"]
    drawn.clear()
    source.show("a", options="{plt:width:130}")
    source.build()
    assert drawn == ["a"]


def test_the_default_template_is_part_of_the_name(source, drawn, monkeypatch):
    source.build()
    drawn.clear()
    monkeypatch.setattr(pio.templates, "default", "plotly_dark")
    source.build()
    assert sorted(drawn) == ["a", "b", "c"]


@pytest.mark.parametrize("library", ["kaleido", "choreographer"])
def test_a_new_version_of_a_library_that_draws_is_noticed(source, drawn, monkeypatch, library):
    source.build()
    drawn.clear()
    version = plot_cache.importlib.metadata.version
    monkeypatch.setattr(
        plot_cache.importlib.metadata, "version", lambda name: "999" if name == library else version(name)
    )
    source.build()
    assert sorted(drawn) == ["a", "b", "c"]


@pytest.mark.skipif(os.name == "nt", reason="the browser is a shell script here")
def test_a_new_browser_is_noticed_and_an_unknown_one_keeps_no_pictures(source, drawn, monkeypatch, tmp_path):
    browser, version = tmp_path / "browser", tmp_path / "version"
    browser.write_text(f'#!/bin/sh\ncat "{version}"\n')
    browser.chmod(0o755)
    monkeypatch.setattr(
        "choreographer.browsers.chromium.Chromium.find_browser", classmethod(lambda cls, **_: str(browser))
    )
    for text, expected in (("1", 3), ("1", 0), ("2", 3), ("", 3), ("", 0)):
        version.write_text(text)
        drawn.clear()
        source.build()
        assert len(drawn) == expected, text
    source.store(cell="2")
    source.build()
    assert len(drawn) == 3  # as nobody can tell whether the browser is the same


@pytest.mark.skipif(os.name == "nt", reason="fontconfig's folders")
def test_a_new_font_is_noticed(source, drawn, monkeypatch, tmp_path):
    fonts, named = tmp_path / "data" / "fonts", tmp_path / "named"
    monkeypatch.setattr(plot_cache.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(fonts.parent))
    monkeypatch.setenv("FONTCONFIG_FILE", str(tmp_path / "fonts.conf"))
    (tmp_path / "fonts.conf").write_text(f"<fontconfig><dir>{named}</dir></fontconfig>")
    source.build()
    for folder in (fonts, named):
        folder.mkdir(parents=True)
        (folder / "circle").symlink_to(folder, target_is_directory=True)
        (folder / "new.ttf").write_bytes(b"font")
        drawn.clear()
        source.build()
        assert len(drawn) == 3
        source.build()
        assert len(drawn) == 3


@pytest.mark.parametrize("figure", [MAP, LINKED, MATHS], ids=["map", "linked-image", "maths"])
def test_a_picture_with_parts_from_elsewhere_is_only_reused_by_the_next_build(source, drawn, figure):
    source.figures = {"a": _figure("red"), "b": figure}
    source.store()
    source.show("a", "b")
    source.build()
    drawn.clear()
    source.build()
    assert drawn == []
    source.store(cell="2")
    source.build()
    assert drawn == ["b"]
    source.show("a")
    source.build()
    source.show("a", "b")
    source.build()
    assert drawn == ["b", "b"]


def test_a_script_of_the_callers_for_the_drawing_is_not_taken_for_the_same(source, drawn, monkeypatch):
    monkeypatch.setattr(pio.defaults, "mathjax", "https://localhost/mathjax.js")
    source.build()
    source.store(cell="2")
    source.build()
    assert sorted(drawn) == sorted([*COLOURS, *COLOURS])


@pytest.mark.parametrize("damage", [lambda b: b[:-20], lambda b: b[:60] + b"?" + b[61:], lambda b: b""])
def test_a_damaged_picture_is_drawn_again(source, drawn, damage):
    first = source.build()
    drawn.clear()
    (picture,) = source.pictures.glob("b_*.png")
    picture.write_bytes(damage(picture.read_bytes()))
    assert source.build() == first
    assert drawn == ["b"]


def test_unused_pictures_go_by_age_and_the_oldest_first_by_size(source, drawn, monkeypatch):
    source.build()
    pictures = {path.name[0]: path for path in source.pictures.glob("*.png")}
    left_over = source.pictures / "tmp_interrupted"
    left_over.mkdir()
    _age(left_over, plot_cache.MAX_AGE + 60)
    source.show("a")

    _age(pictures["a"], plot_cache.MAX_AGE + 60)  # used by this build: noted as such
    _age(pictures["b"], plot_cache.MAX_AGE + 60)
    _age(pictures["c"], plot_cache.MAX_AGE - 3600)
    source.build()
    assert set(source.pictures.iterdir()) == {pictures["a"], pictures["c"]}
    assert time.time() - pictures["a"].stat().st_mtime < 60

    older = shutil.copy(pictures["c"], source.pictures / "older.png")
    _age(older, 7200 + plot_cache.IN_USE)
    _age(pictures["c"], 60 + plot_cache.IN_USE)
    monkeypatch.setattr(
        plot_cache, "MAX_BYTES", sum(path.stat().st_size for path in pictures.values() if path.exists())
    )
    source.build()
    assert set(source.pictures.iterdir()) == {pictures["a"], pictures["c"]}


def test_a_build_leaves_the_pictures_another_one_is_using(source, drawn, monkeypatch):
    """However old the pictures are, and however little room there is."""
    source.build()
    drawn.clear()
    for path in source.pictures.glob("*.png"):
        _age(path, plot_cache.MAX_AGE + 60)
    monkeypatch.setattr(plot_cache, "MAX_BYTES", 0)
    first, second = (OneDoc(source.folder, work_dir=source.work) for _ in range(2))
    prerender = first._collect_and_render_plots_parallel

    def then_another_build():
        prerender()
        monkeypatch.setattr(first, "_collect_and_render_plots_parallel", prerender)
        source.show("a")
        second.get_ast()

    monkeypatch.setattr(first, "_collect_and_render_plots_parallel", then_another_build)
    first.get_ast()
    assert len(list(first.build_dir.glob("00-main/images/*.png"))) == 3
    assert drawn == []


def test_the_browser_gives_the_same_files_as_with_an_empty_cache(source, tmp_path):
    source.build()
    source.store(cell="2")
    source.show("a")
    source.build()
    source.show(*COLOURS)
    kept = source.build(export=True)
    assert len(kept) == 4
    assert kept == source.build(work=tmp_path / "empty", export=True)


def test_a_list_of_the_last_pictures_that_cannot_be_read_counts_as_none(source, drawn):
    source.figures = {"a": MATHS}
    source.store()
    source.show("a")
    source.build()
    names = source.work / ".paradoc_cache" / "last_plots.json"
    assert len(json.loads(names.read_text())) == 1
    names.write_text('["a_')
    source.build()
    assert drawn == ["a", "a"]
