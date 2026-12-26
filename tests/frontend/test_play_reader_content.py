"""What the web reader draws: interactive table rows, footnotes, and documents without a level 1 heading.

Each document is exported as a static site and opened over HTTP, so the reader under test is the one packed in
``frontend.zip``.
"""

from __future__ import annotations

import http.server
import re
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

import pandas as pd
import pytest
from playwright.sync_api import expect

from paradoc import OneDoc
from paradoc.db import dataframe_to_table_data

FILLER = "Filler paragraph with enough words in it to wrap across a line or two of the page.\n\n" * 30


def _write(test_dir: Path, text: str) -> Path:
    main_dir = test_dir / "00-main"
    main_dir.mkdir(parents=True)
    (main_dir / "doc.md").write_text(text, encoding="utf-8")
    return test_dir


@contextmanager
def _serve(directory: Path):
    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _QuietHandler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2.0)


@pytest.fixture
def open_reader(tmp_path, context):
    """Export a markdown text (and tables) as a static site and open it in the reader."""
    with _serve(tmp_path) as base:

        def _open(text: str, tables: dict[str, pd.DataFrame] | None = None, page_view: bool = True, **table_kwargs):
            one = OneDoc(_write(tmp_path / "doc", text), work_dir=tmp_path / "work")
            for key, df in (tables or {}).items():
                one.db_manager.add_table(dataframe_to_table_data(key=key, df=df, caption="A table", **table_kwargs))
            assert one.export_static(tmp_path / "site"), "export_static failed"
            context.add_init_script(f"localStorage.setItem('paradoc-page-view', '{int(page_view)}')")
            page = context.new_page()
            page.goto(f"{base}/site/index.html")
            return page

        yield _open


# --- Interactive table -------------------------------------------------------------------------


def _open_interactive_table(open_reader, df: pd.DataFrame, **table_kwargs):
    page = open_reader("# Chapter\n\n{{__data__}}\n", {"data": df}, **table_kwargs)
    page.locator("div.relative.group table").first.wait_for(state="visible", timeout=15000)
    page.locator("div.relative.group").first.hover()
    page.locator('button:has-text("Interactive")').first.click()
    page.locator('input[placeholder*="Filter"]').first.wait_for(state="visible", timeout=15000)
    return page


def _rows(page) -> list[list[str]]:
    return page.locator("[data-search-root] tbody tr").evaluate_all(
        "rows => rows.map(r => Array.from(r.cells, c => c.textContent.trim()))"
    )


def test_interactive_table_keeps_row_order_with_a_column_named_index(open_reader):
    df = pd.DataFrame({"index": [3, 1, 2], "name": ["x", "y", "z"]})
    page = _open_interactive_table(open_reader, df, show_index=False)

    assert _rows(page) == [["3", "x"], ["1", "y"], ["2", "z"]]

    page.locator("thead span", has_text=re.compile(r"^index$")).click()
    assert _rows(page) == [["1", "y"], ["2", "z"], ["3", "x"]]


def test_interactive_table_takes_any_column_name(open_reader):
    names = ["__proto__", "constructor", "0", "1", "toString"]
    df = pd.DataFrame([[f"r{r}c{c}" for c in range(len(names))] for r in range(3)], columns=names)
    page = _open_interactive_table(open_reader, df, show_index=False)

    everything = [[f"r{r}c{c}" for c in range(len(names))] for r in range(3)]
    assert _rows(page) == everything
    for col in range(len(names)):
        field = page.locator("thead input").nth(col)
        assert field.input_value() == ""
        field.fill(f"r1c{col}")
        assert _rows(page) == [everything[1]], names[col]
        field.fill("")
    assert _rows(page) == everything


# --- Footnotes ---------------------------------------------------------------------------------

NOTES_DOC = r"""# One

Text[^a] and inline^[Inline *slanted* note.] words.

[^a]: Long note with a [link](https://example.com/) and $x^2$.

    Second block of the note.

    - item of the note

| A^[Head note.] | B |
|----------------|---|
| 1^[Cell note.] | 2 |

: Table caption^[Caption note.]

![Figure caption^[Figure note.]](img.png){#fig:f1}

# Two^[Title note.]

Last^[Last note.] words.
"""


def _in_view(page, locator) -> None:
    page.wait_for_function(
        """el => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= window.innerHeight }""",
        arg=locator.element_handle(),
        timeout=15000,
    )


@pytest.mark.parametrize("page_view", [True, False], ids=["page-view", "scroll-view"])
def test_footnotes_show_numbered_marks_and_their_text(open_reader, tmp_path, page_view):
    from PIL import Image

    (tmp_path / "doc" / "00-main").mkdir(parents=True)
    Image.new("RGB", (20, 20), "red").save(tmp_path / "doc" / "00-main" / "img.png")
    (tmp_path / "doc" / "00-main").rename(tmp_path / "img_dir")
    (tmp_path / "doc").rmdir()
    text = NOTES_DOC.replace("img.png", (tmp_path / "img_dir" / "img.png").as_posix())
    page = open_reader(text, page_view=page_view)

    marks = page.locator("[data-search-root] [role='doc-noteref']")
    expect(marks).to_have_count(8, timeout=15000)
    # Reading order, as the HTML export counts: a table's caption comes before its cells.
    assert page.locator("td [role='doc-noteref']").inner_text() == "5"
    assert page.locator("th [role='doc-noteref']").inner_text() == "4"
    assert page.locator("figcaption [role='doc-noteref']").inner_text() == "6"
    assert page.locator("h1 [role='doc-noteref']").inner_text() == "7"
    assert sorted(marks.all_inner_texts()) == [str(n) for n in range(1, 9)]

    # The texts stand at the end of the chapter they belong to, with all their blocks.
    chapters = page.locator("[data-section-index]")
    notes = [chapters.nth(i).locator("[role='doc-footnote']") for i in range(2)]
    expect(notes[0]).to_have_count(6)
    expect(notes[1]).to_have_count(2)
    first = notes[0].first
    expect(first).to_contain_text("Long note with a link and")
    expect(first).to_contain_text("Second block of the note.")
    expect(first.locator("li")).to_have_text("item of the note")
    expect(first.locator("a[href='https://example.com/']")).to_have_text("link")
    expect(first.locator(".katex")).to_have_count(1)
    expect(notes[0].nth(1).locator("em")).to_have_text("slanted")
    assert "Title note." in notes[1].first.inner_text()

    # The mark's copy in the image's alternative text is no note, and no "[object Object]" either.
    assert page.locator("figure img").get_attribute("alt") == "Figure 1.1: Figure caption"

    ids = page.locator("[data-search-root] [role='doc-noteref'], [data-search-root] [role='doc-footnote']")
    ids = ids.evaluate_all("els => els.map(e => e.id)")
    assert all(ids) and len(set(ids)) == 16


def test_footnote_links_there_and_back(open_reader):
    page = open_reader(f"# One\n\nStart^[The note.] here.\n\n{FILLER}\n# Two\n\nEnd.\n")
    mark = page.locator("[role='doc-noteref']")
    mark.wait_for(timeout=15000)
    note = page.locator("[role='doc-footnote']")
    mark.click()
    _in_view(page, note)
    page.locator("[role='doc-backlink']").click()
    _in_view(page, mark)


def test_footnote_numbers_do_not_wait_for_nor_load_later_chapters(open_reader):
    n = 8
    page = open_reader("".join(f"# Chapter {i}\n\nWord^[Note of {i}.] here.\n\n{FILLER}" for i in range(1, n + 1)))
    marks = page.locator("[role='doc-noteref']")
    marks.first.wait_for(timeout=15000)
    page.wait_for_timeout(1000)

    # The first chapters only; the rest are still placeholders.
    drawn = marks.count()
    assert 0 < drawn < n
    assert page.locator("[data-section-placeholder]").count() == n - drawn
    assert marks.all_inner_texts() == [str(i + 1) for i in range(drawn)]

    # A jump to the last chapter draws the ones before it, and leaves the first numbers alone.
    page.locator("aside a", has_text=f"Chapter {n}").first.click()
    expect(marks).to_have_count(n, timeout=15000)
    assert marks.all_inner_texts() == [str(i + 1) for i in range(n)]
    expect(page.locator("[role='doc-footnote']").last).to_contain_text(f"Note of {n}.")


# --- Documents without a level 1 heading ---------------------------------------------------------

LOW_HEADINGS = {
    "level-2": "Opening words.\n\n## First part\n\nAlpha text.\n\n### Deeper\n\nBeta text.\n\n## Second part\n\nEnd.\n",
    "level-3-first": "### Low start\n\nAlpha text.\n\n## Then higher\n\nBeta text.\n\n### Under it\n\nEnd.\n",
    "appendix": "## First part\n\nAlpha text.\n\n\\appendix\n\n## Extra\n\nBeta text.\n\n### Under it\n\nEnd.\n",
}


@pytest.mark.parametrize("page_view", [True, False], ids=["page-view", "scroll-view"])
@pytest.mark.parametrize("name", list(LOW_HEADINGS))
def test_document_without_level_1_heading_is_drawn(open_reader, name, page_view):
    text = LOW_HEADINGS[name]
    page = open_reader(text, page_view=page_view)
    page.locator("aside a").first.wait_for(timeout=15000)
    reader = page.locator("[data-search-root]")

    for words in [line for line in text.splitlines() if line and line[0] not in "#\\"]:
        expect(reader.get_by_text(words, exact=True)).to_be_visible(timeout=5000)
    headings = reader.locator("h1, h2, h3")
    expect(headings).to_have_count(text.count("# "))
    # The outline and the text print the same numbers.
    outline = [t.split() for t in page.locator("aside nav").first.locator("a").all_inner_texts()]
    assert [t.split() for t in headings.all_inner_texts()] == outline


@pytest.mark.parametrize("name", list(LOW_HEADINGS))
def test_low_headings_are_numbered_as_in_the_html_export(open_reader, context, tmp_path, name):
    text = LOW_HEADINGS[name]
    page = open_reader(text)
    reader_headings = page.locator("[data-search-root]").locator("h2, h3")
    expect(reader_headings).to_have_count(text.count("# "), timeout=15000)

    one = OneDoc(_write(tmp_path / "html_doc", text), work_dir=tmp_path / "html_work")
    one.compile("Out", export_format="html")
    html = context.new_page()
    html.goto((tmp_path / "html_work" / "_dist" / "Out.html").as_uri())
    html.locator(".navbar").wait_for(timeout=15000)

    printed = html.locator(".content").locator("h2, h3").all_inner_texts()
    # The reader separates number and title by a margin, the HTML export by a space.
    assert ["".join(t.split()) for t in reader_headings.all_inner_texts()] == ["".join(t.split()) for t in printed]
