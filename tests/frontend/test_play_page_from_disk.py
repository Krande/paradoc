"""The reader opened from disk gets a document from the preview's two servers."""

from pathlib import Path

import pytest
from PIL import Image

from paradoc import OneDoc
from paradoc.frontend.frontend_handler import FrontendHandler


@pytest.fixture
def doc_with_image(tmp_path):
    source = tmp_path / "page_from_disk"
    main = source / "00-main"
    main.mkdir(parents=True)
    Image.new("RGB", (30, 20), "red").save(main / "red.png")
    (main / "test.md").write_text("# From the relay\n\nA line of text.\n\n![A red area](red.png){#fig:red}\n")
    return OneDoc(source, work_dir=tmp_path / "work")


def test_page_from_disk_shows_a_document_and_its_image(doc_with_image, page, wait_for_frontend, ws_server):
    handler = FrontendHandler(doc_with_image)
    assert handler.ensure_frontend_extracted()
    page.goto(Path(handler.index_html).as_uri())
    wait_for_frontend(page)
    assert handler.wait_for_frontend_connection()

    assert doc_with_image.get_ast().send_to_frontend(embed_images=False, auto_open_frontend=False)

    page.get_by_text("A line of text.").wait_for(timeout=15000)
    page.wait_for_function(
        "() => [...document.images].some(i => i.src.startsWith('http://localhost:13580/') && i.naturalWidth === 30)",
        timeout=15000,
    )
    # What the reader's script reads has to be allowed for the origin of a page from disk.
    title = page.evaluate(
        "async () => (await (await fetch(window.__PARADOC_HTTP_DOC_BASE + 'manifest.json')).json()).docId"
    )
    assert title
