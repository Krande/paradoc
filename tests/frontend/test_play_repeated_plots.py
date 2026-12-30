"""The reader opens the data of the plot that a figure shows, also when its label is the key of another plot."""

import json
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pandas as pd
import pytest

from paradoc import OneDoc
from paradoc.db import dataframe_to_plot_data

Image = pytest.importorskip("PIL.Image")


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture
def open_site(tmp_path, monkeypatch, page):
    """Open a document of ``text`` with the stored plots ``case`` and ``case_1`` in the reader."""

    def write_images(fig, file, format, width, height):
        for path in file:
            Image.new("RGB", (400, 200), "blue").save(path)

    monkeypatch.setattr("plotly.io.write_images", write_images)
    servers = []

    def _open(text):
        main = tmp_path / "doc" / "00-main"
        main.mkdir(parents=True)
        (main / "a.md").write_text(f"# Chapter\n\n{text}\n", encoding="utf-8")
        one = OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")
        for key in ("case", "case_1"):
            df = pd.DataFrame({"x": [1, 2], "y": [1, 2]})
            one.db_manager.add_plot(dataframe_to_plot_data(key=key, df=df, plot_type="line", caption=f"Plot {key}"))
        site = tmp_path / "site"
        assert one.export_static(site)
        servers.append(ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(site))))
        Thread(target=servers[0].serve_forever, daemon=True).start()
        page.goto(f"http://127.0.0.1:{servers[0].server_port}/index.html")
        page.locator("[data-search-root] h1").first.wait_for(timeout=30000)
        index = json.loads((site / "plots_index.json").read_text(encoding="utf-8"))
        return {entry["file"].rsplit("/", 1)[-1]: key for key, entry in index.items()}

    yield _open
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "uses, shown",
    [
        (["case", "case", "case_1(no_caption=True)"], ["case", "case"]),
        (["case_1(no_caption=True)", "case", "case"], ["case", "case"]),
        (["case", "case"], ["case", "case"]),
        (["case", "case_1", "case"], ["case", "case_1", "case"]),
    ],
    ids=["other-without-caption", "other-first", "other-not-printed", "other-with-caption"],
)
def test_a_figure_opens_the_data_of_its_own_plot(open_site, page, wait_for_images, uses, shown):
    """An image without a caption has no interactive figure."""
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    files = open_site("\n\n".join(f"${{ {use} }}" for use in uses))
    figures = page.locator("[data-search-root] div.group.relative")
    figures.nth(len(shown) - 1).wait_for(timeout=10000)
    assert figures.count() == len(shown)
    for i, key in enumerate(shown):
        # Each figure on a fresh page: data that is loaded once is not requested again.
        page.reload()
        requests.clear()
        figures.nth(i).wait_for(timeout=30000)
        wait_for_images(page)
        figures.nth(i).hover()
        figures.nth(i).locator("button:has-text('Interactive')").click()
        page.locator("svg.main-svg").first.wait_for(timeout=30000)
        fetched = [re.split(r"[?#]", url)[0].rsplit("/", 1)[-1] for url in requests if "/_plots/" in url]
        assert [files[name] for name in fetched] == [key]
        caption = figures.nth(i).locator("figcaption").inner_text()
        assert caption.endswith(f"Plot {key}")
