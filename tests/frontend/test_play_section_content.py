"""The reader shows the text before the first heading, whole headings, and every image."""

from __future__ import annotations

import functools
import http.server
import shutil
import threading
import time

import pytest

from paradoc import OneDoc

Image = pytest.importorskip("PIL.Image")

TEXT = """Opening words with ![open](images/open.png) and a [link](#second).

# First `code` and *slanted* title

| Head |
|------|
| ![cell](images/cell.png) |

[![linked](images/linked.png)](https://example.org)

Some *slanted ![slanted](images/slanted.png)* text.

Term

:   Meaning ![meaning](images/meaning.png)

![spaced](<images/a b.png>)

## Below

{filler}

# Second

Last words.
"""
IMAGES = ["open", "cell", "linked", "slanted", "meaning", "a b"]


@pytest.fixture
def one(tmp_path):
    main = tmp_path / "doc" / "00-main"
    (main / "images").mkdir(parents=True)
    for i, name in enumerate(IMAGES):
        Image.new("RGB", (20 + i, 20), (255, 0, 0)).save(main / "images" / f"{name}.png")
    (main / "text.md").write_text(TEXT.replace("{filler}", "Filler words.\n\n" * 80), encoding="utf-8")
    return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")


@pytest.fixture
def static_site(one, tmp_path):
    assert one.export_static(tmp_path / "site")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path / "site"))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as httpd:
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        yield f"http://127.0.0.1:{httpd.server_address[1]}/index.html"
        httpd.shutdown()


@pytest.fixture
def served_site(one, tmp_path):
    pytest.importorskip("fastapi")
    uvicorn = pytest.importorskip("uvicorn")
    from paradoc.docstore import LocalDocStore
    from paradoc.frontend.frontend_handler import FrontendHandler
    from paradoc.serve.app import create_app

    one.compile("Doc", export_format="html")
    handler = FrontendHandler(one, host="localhost", port=13579)
    assert handler.ensure_frontend_extracted()
    shutil.copytree(tmp_path / "work" / "_build", tmp_path / "store" / "shared" / "Doc")
    app = create_app(doc_store=LocalDocStore(tmp_path / "store"), static_dir=handler.resources_dir)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "the server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/?doc=Doc"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.mark.parametrize("page_view", ["1", "0"], ids=["page-view", "scroll-view"])
@pytest.mark.parametrize("site", ["static_site", "served_site"])
def test_the_reader_shows_all_content(request, context, site, page_view):
    context.add_init_script(f"localStorage.setItem('paradoc-page-view', '{page_view}')")
    page = context.new_page()
    page.set_default_timeout(15000)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(request.getfixturevalue(site))
    reader = page.locator("[data-search-root]")
    reader.locator("h1").first.wait_for()

    # The opening text stands above the first heading, which is still chapter 1.
    opening = reader.get_by_text("Opening words with")
    heading = reader.locator("h1").first
    assert opening.bounding_box()["y"] < heading.bounding_box()["y"]
    assert heading.inner_text() == "1First code and slanted title"  # a margin sets the number apart
    outline = page.locator("aside nav").first
    assert outline.locator("a").all_inner_texts() == ["1First code and slanted title", "1.1Below", "2Second"]

    for text in ("Term", "Meaning"):
        assert reader.get_by_text(text).first.is_visible()

    # Every image has loaded, each its own file (they differ in width).
    for i, name in enumerate(IMAGES):
        img = reader.locator("img").nth(i)
        img.scroll_into_view_if_needed()
        page.wait_for_function("e => e.complete && e.naturalWidth > 0", arg=img.element_handle())
        assert img.evaluate("e => e.naturalWidth") == 20 + i, name

    # A link in the opening text, and the outline, lead to their headings.
    in_view = """id => { const h = [...document.querySelectorAll('h1, h2')].find(e => e.id === id);
                         const r = h && h.getBoundingClientRect(); return r && r.top >= 0 && r.top < innerHeight }"""
    for click, target in [
        (reader.locator("a[href='#second']"), "second"),
        (outline.locator("a[href='#below']"), "below"),
        (outline.locator("a").first, "first-code-and-slanted-title"),
    ]:
        click.dispatch_event("click")  # an entry closes the outline: the next one is hidden
        page.wait_for_function(in_view, arg=target)
    assert not errors, errors
