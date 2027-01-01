"""The picture of a plot in a build is that of the plot as it is then, not of an earlier build."""

import pathlib
import re

import plotly.graph_objects as go
import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.db import PlotData
from paradoc.exceptions import BuildFailed

RED, GREEN = (255, 0, 0), (0, 128, 0)
SIZE = {"width": 120, "height": 80}


@pytest.fixture
def rendered(monkeypatch):
    """Paint a figure's background colour instead of starting a browser; the list of what was painted."""
    calls = []

    def paint(fig, file, width, height):
        calls.append(fig.layout.paper_bgcolor)
        Image.new("RGB", (width, height), fig.layout.paper_bgcolor).save(file)

    def write_images(fig, file, format, width, height):
        for one in zip(fig, file, width, height):
            paint(*one)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    monkeypatch.setattr(
        go.Figure, "write_image", lambda self, file, format, width, height: paint(self, file, width, height)
    )
    return calls


def _document(tmp_path, text="${ plot }") -> OneDoc:
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True, exist_ok=True)
    (main / "main.md").write_text(f"# A\n\n{text}\n", encoding="utf-8")
    return OneDoc(main.parent, work_dir=tmp_path / "work")


def _store(one, colour, updated_at="2020-01-02 00:00:00"):
    figure = {"data": [], "layout": {"paper_bgcolor": colour}}
    one.db_manager.add_plot(PlotData(key="plot", plot_type="plotly", data=figure, caption="Plot", **SIZE))
    one.db_manager.connection.execute("UPDATE plots SET updated_at = ?", (updated_at,))
    one.db_manager.connection.commit()


def _store_custom(one, colour):
    data = PlotData(key="plot", plot_type="custom", custom_function_name="f", data={}, caption="Plot", **SIZE)
    one.db_manager.add_plot(data)
    one.plot_renderer.register_custom_function("f", lambda _: go.Figure(layout={"paper_bgcolor": colour}))


def _pixel(one, name="plot"):
    with Image.open(one.build_dir / "00-main" / "images" / f"{name}.png") as im:
        return im.convert("RGB").getpixel((1, 1))


def _cached(one) -> list[pathlib.Path]:
    return sorted((one.work_dir / ".paradoc_cache" / "rendered_plots").iterdir())


UPDATED_AT = pytest.mark.parametrize(
    "updated_at", ["2020-01-02 00:00:00", "2020-01-01 00:00:00"], ids=["same-second", "older"]
)


@UPDATED_AT
def test_a_changed_plot_is_rendered_again_whatever_its_time(tmp_path, rendered, updated_at):
    one = _document(tmp_path)
    _store(one, "red")
    one.get_ast()
    assert _pixel(one) == RED
    _store(one, "green", updated_at)
    one.get_ast()
    assert _pixel(one) == GREEN
    assert len(_cached(one)) == 2  # the picture no longer used stays for a while


def test_a_changed_plot_is_rendered_again_by_the_browser(tmp_path):
    one = _document(tmp_path)
    for colour, pixel in (("red", RED), ("green", GREEN)):
        _store(one, colour)
        one.get_ast()
        assert _pixel(one) == pixel


def test_an_unchanged_plot_is_not_rendered_again(tmp_path, rendered):
    for updated_at in ("2020-01-01 00:00:00", "2020-01-02 00:00:00"):
        one = _document(tmp_path)
        _store(one, "red", updated_at)
        one.get_ast()
        assert _pixel(one) == RED
        one.db_manager.close()
    assert rendered == ["red"]


def test_the_order_of_the_columns_is_part_of_the_picture(tmp_path, rendered):
    one = _document(tmp_path)
    for columns in ({"a": [1, 2], "b": [3, 5]}, {"b": [3, 5], "a": [1, 2]}):  # the first one is x
        one.db_manager.add_plot(PlotData(key="plot", plot_type="line", data={"data": columns}, caption="Plot"))
        one.get_ast()
    assert len(rendered) == 2


def test_a_changed_custom_function_is_rendered_again(tmp_path, rendered):
    one = _document(tmp_path)
    for colour, pixel in (("red", RED), ("green", GREEN)):
        _store_custom(one, colour)
        one.get_ast()
        assert _pixel(one) == pixel


def test_a_custom_function_is_rendered_once_in_every_build(tmp_path, rendered):
    one = _document(tmp_path, "${ plot }\n\n${ plot }")
    _store_custom(one, "red")
    for n in (1, 2):
        one.compile("out", export_format="html")
        assert rendered == ["red"] * n
        assert _pixel(one) == _pixel(one, "plot_1") == RED


def test_an_interrupted_render_leaves_no_picture_to_reuse(tmp_path, rendered, monkeypatch):
    one = _document(tmp_path)
    _store(one, "red")
    one.get_ast()

    def interrupted(fig, file, **_):
        pathlib.Path(file[0]).write_bytes(b"half a picture")
        raise KeyboardInterrupt

    for colour, pixel in (("green", GREEN), ("red", RED)):
        _store(one, colour)
        with monkeypatch.context() as m:
            m.setattr("plotly.io.write_images", interrupted)
            try:
                one.get_ast()
            except KeyboardInterrupt:
                pass
        one.get_ast()
        assert _pixel(one) == pixel


def test_a_failed_render_is_an_error_not_the_earlier_picture(tmp_path, rendered, monkeypatch):
    one = _document(tmp_path)
    _store_custom(one, "red")
    one.get_ast()

    def fail(*args, **kwargs):
        raise RuntimeError("no picture")

    monkeypatch.setattr("plotly.io.write_images", fail)
    monkeypatch.setattr(go.Figure, "write_image", fail)
    monkeypatch.setattr("plotly.io._kaleido.get_chrome", lambda: None)
    with pytest.raises(BuildFailed, match="no picture"):
        one.compile("out", export_format="html")


@pytest.mark.parametrize("key", ["../../../../x", "{tmp}/x"], ids=["relative", "absolute"])
def test_a_key_that_leads_out_of_the_work_directory_writes_nothing_there(tmp_path, rendered, key):
    key = key.format(tmp=tmp_path.as_posix())
    main = tmp_path / "doc" / "00-main"
    main.mkdir(parents=True)
    (main / "main.md").write_text(f"# A\n\n{{{{__{key}__}}}}\n\n{{{{__plot__}}}}\n", encoding="utf-8")
    one = OneDoc(main.parent, work_dir=tmp_path / "out" / "work")
    figure = {"data": [], "layout": {"paper_bgcolor": "red"}}
    for name in (key, "plot"):
        one.db_manager.add_plot(PlotData(key=name, plot_type="plotly", data=figure, caption=name, **SIZE))

    def outside():
        return {path for path in tmp_path.rglob("*") if one.work_dir not in path.parents}

    before = outside()
    with pytest.raises((BuildFailed, OSError)) as failed:
        one.compile("out", export_format="html")
    assert outside() == before
    assert re.search(rf'"{re.escape(key)}_120x80_\w+\.png" leads out of', str(failed.value))
    assert [(error.kind, error.name) for error in failed.value.errors] == [("plot", key)]
    assert _pixel(one) == RED  # the other plot is shown
    assert [path.name.rsplit("_", 1)[0] for path in _cached(one)] == ["plot_120x80"]
