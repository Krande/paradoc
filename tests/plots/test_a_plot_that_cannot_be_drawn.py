"""A plot that can't be drawn is an error of its own: the pictures finished beside it are kept."""

import pathlib

import plotly.graph_objects as go
import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.db import PlotData
from paradoc.exceptions import BuildFailed

COLOURS = ("red", "green", "blue")


class Browser:
    """Draws a figure's background colour, and nothing for a black one; notes each try."""

    def __init__(self):
        self.batches, self.singles = [], []
        self.fail_after = None  # the first batch raises after so many pictures
        self.half = False  # leave the start of a file for what isn't drawn

    def paint(self, fig, file, width, height):
        if fig.layout.paper_bgcolor == "black":
            if self.half:
                pathlib.Path(file).write_bytes(b"\x89PNG\r\n\x1a\n\0\0")
            return False
        Image.new("RGB", (width, height), fig.layout.paper_bgcolor).save(file)
        return True

    def write_images(self, fig, file, format, width, height):
        self.batches.append([one.layout.paper_bgcolor for one in fig])
        for i, one in enumerate(zip(fig, file, width, height)):
            if len(self.batches) == 1 and i == self.fail_after:
                raise RuntimeError("the browser ended")
            self.paint(*one)

    def write_image(self, fig, file, format, width, height):
        self.singles.append(fig.layout.paper_bgcolor)
        if not self.paint(fig, file, width, height):
            raise ValueError("can't draw black")


@pytest.fixture
def browser(monkeypatch):
    fake = Browser()
    monkeypatch.setattr("plotly.io.write_images", fake.write_images)
    monkeypatch.setattr("plotly.io._kaleido.get_chrome", lambda: None)
    monkeypatch.setattr(go.Figure, "write_image", lambda self, *args, **kwargs: fake.write_image(self, *args, **kwargs))
    return fake


def _document(tmp_path, colours) -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text("# A\n\n" + "\n\n".join(f"${{ {c} }}" for c in colours), encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "work")
    for colour in colours:
        figure = {"data": [{"type": "scatter", "x": [1, 2], "y": [3, 4]}], "layout": {"paper_bgcolor": colour}}
        one.db_manager.add_plot(
            PlotData(key=colour, plot_type="plotly", data=figure, caption=colour, width=120, height=80)
        )
    return one


def _shown(one) -> dict:
    return {f.stem: Image.open(f).convert("RGB").getpixel((1, 1)) for f in one.build_dir.glob("00-main/images/*.png")}


@pytest.mark.parametrize("half", [False, True], ids=["no-file", "half-a-file"])
def test_only_the_plot_that_failed_is_tried_again(tmp_path, browser, half):
    browser.half = half
    one = _document(tmp_path, ("red", "black", "green", "blue"))
    with pytest.raises(BuildFailed) as failed:
        one.compile("out", export_format="html")
    assert [(e.kind, e.name, e.message) for e in failed.value.errors] == [("plot", "black", "can't draw black")]
    assert browser.batches == [["red", "black", "green", "blue"]]
    assert set(browser.singles) == {"black"}
    assert _shown(one) == {"red": (255, 0, 0), "green": (0, 128, 0), "blue": (0, 0, 255)}


def test_a_batch_that_breaks_off_is_continued(tmp_path, browser):
    browser.fail_after = 2
    one = _document(tmp_path, COLOURS)
    one.compile("out", export_format="html")
    assert browser.batches == [list(COLOURS), ["blue"]]
    assert browser.singles == []
    assert set(_shown(one)) == set(COLOURS)
