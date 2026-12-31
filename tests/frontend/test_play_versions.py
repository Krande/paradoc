"""An open page of the web reader stays on one version of its document.

A new version can go live at any time. The manifest's answer names its version, and every later request of the page
names that one, so that nothing of another version gets into the text. Once the server no longer has it (410), the
page says so and offers to load the live one.

Real server on a folder, real browser. Every file of a bundle holds the word ``marker-<n>``, n being the version.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import socket
import struct
import threading
import time
import urllib.request
import uuid
import zlib
from collections import Counter
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

from paradoc.db import DbManager, PlotData, TableData, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore  # noqa: E402
from paradoc.frontend.frontend_handler import FrontendHandler  # noqa: E402
from paradoc.serve.app import create_app  # noqa: E402

GONE = "This version of the document is no longer available."
FILLERS = 4
LAST = FILLERS + 1
DAY_MS = 24 * 3600 * 1000


# ---------------- a bundle ----------------


def _png(marker: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    size = 60
    rows = (b"\0" + b"\x40\x80\xc0" * size) * size
    head = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"tEXt", b"Comment\0" + marker)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _glb(marker: str) -> bytes:
    """One triangle."""
    points = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    scene = {
        "asset": {"version": "2.0", "generator": marker},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [1, 1, 0]}
        ],
        "bufferViews": [{"buffer": 0, "byteLength": len(points)}],
        "buffers": [{"byteLength": len(points)}],
    }
    text = json.dumps(scene).encode()
    text += b" " * (-len(text) % 4)
    chunks = struct.pack("<II", len(text), 0x4E4F534A) + text + struct.pack("<II", len(points), 0x004E4942) + points
    return struct.pack("<III", 0x46546C67, 2, 12 + len(chunks)) + chunks


def _words(text: str) -> list:
    out: list = []
    for word in text.split():
        out += [{"t": "Str", "c": word}, {"t": "Space"}]
    return out[:-1]


def _para(*inlines) -> dict:
    return {"t": "Para", "c": list(inlines)}


def _figure(figure_id: str, src: str, caption: str, attributes=()) -> dict:
    image = {"t": "Image", "c": [["", [], [list(a) for a in attributes]], _words(caption), [src, ""]]}
    return {
        "t": "Figure",
        "c": [[figure_id, [], []], [None, [{"t": "Plain", "c": _words(caption)}]], [{"t": "Plain", "c": [image]}]],
    }


def _table(table_id: str, text: str) -> dict:
    empty = ["", [], []]
    cell = [empty, {"t": "AlignDefault"}, 1, 1, [{"t": "Plain", "c": _words(text)}]]
    body = [empty, 0, [], [[empty, [cell]]]]
    columns = [[{"t": "AlignDefault"}, {"t": "ColWidthDefault"}]]
    return {"t": "Table", "c": [[table_id, [], []], [None, []], columns, [empty, []], [body], [empty, []]]}


def make_bundle(n: int, tmp_path, doc="doc", model_key="cad", model=None) -> dict[str, bytes]:
    """A document of a first chapter, a few of plain text, and a last one that is only rendered when scrolled to."""
    marker = f"marker-{n}"
    api = f"/api/docs/{doc}/files"
    chapters = [
        (
            "First",
            [
                _para(*_words(f"First words of {marker}.")),
                _para(
                    {"t": "Link", "c": [["", [], [["target", "_blank"]]], _words("The note"), [f"{api}/note.txt", ""]]}
                ),
                {
                    "t": "RawBlock",
                    "c": ["html", f'<img class="raw" src="{api}/raw.png"><a class="raw" href="#x">x</a>'],
                },
            ],
        ),
        *((f"Filler {i}", [_para(*_words("Plain words. " * 60)) for _ in range(12)]) for i in range(FILLERS)),
        (
            "Last",
            [
                _para(*_words(f"Last words of {marker}.")),
                _figure("fig:photo", "photo.png?v=abc", f"Photo of {marker}"),
                _figure("fig:wave", "wave.png?v=abc", f"Wave of {marker}"),
                _table("tbl:sizes", f"Static table of {marker}"),
                _figure("fig:cad", "cad.png", f"Model of {marker}", [("data-3d-key", model_key)]),
                _figure("fig:fea", "fea.png", f"Analysis of {marker}", [("data-3d-key", "fea")]),
            ],
        ),
    ]
    metas = [
        {"id": title.lower().replace(" ", "-"), "title": title, "level": 1, "index": i, "isAppendix": False}
        for i, (title, _) in enumerate(chapters)
    ]
    plot = {
        "key": "wave",
        "plot_type": "line",
        "caption": f"Wave of {marker}",
        "width": 400,
        "height": 300,
        "figure": {"data": [{"type": "scatter", "y": [1, 2]}], "layout": {"title": {"text": f"Plot of {marker}"}}},
    }
    table = TableData(
        key="sizes",
        columns=[{"name": "size", "data_type": "str"}],
        cells=[{"row_index": 0, "column_name": "size", "value": f"Data table of {marker}"}],
        caption=f"Sizes of {marker}",
    )
    model = model or _glb(marker)
    files = {
        "manifest.json": {"doc_id": doc, "paradoc_version": "0", "published_at": f"2026-01-0{n}T00:00:00+00:00"},
        "static/manifest.json": {"docId": doc, "sections": metas, "note": marker},
        "static/plots_index.json": {"wave": {"caption": f"Wave of {marker}", "width": 400, "height": 300}},
        "static/_plots/wave.json": plot,
        "static/tables.json": {"sizes": json.loads(table.model_dump_json())},
        "assets/presets.json": {
            "iso_3": {
                "azimuth_deg": -135,
                "elevation_deg": 30,
                "fov_deg": 45,
                "distance": "fit",
                "target": "bbox_center",
                "margin": 0.1,
                "roll_deg": 0,
                "note": marker,
            }
        },
        "assets/3d/fea/fea.manifest.json": {
            "note": marker,
            "mesh": {"url": "mesh.glb"},
            "fields": [{"category": "displacement", "n_steps": 1, "blob": {"url": "fields/u.bin"}}],
        },
        "assets/3d/fea/mesh.glb": _glb(marker),
        "assets/3d/fea/fields/u.bin": marker.encode(),
        "assets/3d/cad.glb": model,
        "assets/3d/cad.png": _png(marker.encode()),
        "files/note.txt": f"Note of {marker}".encode(),
        "files/odd #1.txt": b"The name has a character that starts the fragment of an address.",
        "files/raw.png": _png(marker.encode()),
        "files/photo.png": _png(marker.encode()),
        "files/wave.png": _png(marker.encode()),
    }
    for i, (meta, (title, blocks)) in enumerate(zip(metas, chapters)):
        head = {"t": "Header", "c": [1, [meta["id"], [], []], _words(title)]}
        files[f"static/sections/{i}.json"] = {"section": meta, "doc": {"blocks": [head, *blocks]}, "note": marker}

    path = tmp_path / f"{uuid.uuid4().hex}.sqlite"
    db = DbManager(path)
    db.add_plot(PlotData(key="wave", plot_type="custom", data={}, caption=marker))
    db.add_table(table)
    for key, metadata in ((model_key, {}), ("fea", {"fea_bundle_dir": "assets/3d/fea"})):
        db.add_three_d(
            ThreeDData(
                key=key,
                glb_path="assets/3d/cad.glb",
                caption=marker,
                sha256=hashlib.sha256(model).hexdigest(),
                size=len(model),
                source_type="test",
                metadata={"image_path": "assets/3d/cad.png", **metadata},
            )
        )
    db.close()
    files["paradoc.sqlite"] = path.read_bytes()
    return {rel: data if isinstance(data, bytes) else json.dumps(data).encode() for rel, data in files.items()}


# ---------------- the server, and publishing to it ----------------


class Site:
    def __init__(self, url, root, tmp_path):
        self.url = url
        self.root = root
        self.tmp_path = tmp_path

    def _send(self, method, path, data):
        with urllib.request.urlopen(urllib.request.Request(self.url + path, data=data, method=method)) as res:
            assert res.status == 200

    def publish(self, n, doc="doc", **options) -> str:
        """Publish version ``n`` in one step; returns its id."""
        files = make_bundle(n, self.tmp_path, doc, **options)
        upload = uuid.uuid4().hex
        for rel, data in files.items():
            self._send("PUT", f"/api/scopes/shared/docs/{doc}/bundle/{urllib.request.quote(rel)}?upload={upload}", data)
        body = json.dumps({"upload": upload, "files": {rel: len(data) for rel, data in files.items()}}).encode()
        self._send("POST", f"/api/scopes/shared/docs/{doc}/publish", body)
        return upload

    def publish_file_by_file(self, n, doc="doc"):
        """Publish as an older client does: the document then has no version."""
        for rel, data in make_bundle(n, self.tmp_path, doc).items():
            self._send("PUT", f"/api/scopes/shared/docs/{doc}/bundle/{urllib.request.quote(rel)}", data)

    def remove(self, version, doc="doc"):
        """What the clean-up does to a version that was replaced a day ago."""
        (folder,) = self.root.rglob(f"{doc}/.versions/{version}")
        shutil.rmtree(folder)

    def delete(self, doc="doc"):
        self._send("DELETE", f"/api/scopes/shared/docs/{doc}", None)


@pytest.fixture
def site(tmp_path):
    frontend = FrontendHandler(None)
    assert frontend.ensure_frontend_extracted()
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(doc_store=LocalDocStore(root), static_dir=frontend.resources_dir)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "the server did not start"
        time.sleep(0.02)
    try:
        yield Site(f"http://127.0.0.1:{listener.getsockname()[1]}", root, tmp_path)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


# ---------------- a reader ----------------


class Reader:
    """A page with a document, and every request it makes for one."""

    def __init__(self, page, site):
        self.page = page
        self.site = site
        self.requests = []
        page.set_default_timeout(20000)
        page.on("request", self._note)

    def _note(self, request):
        if re.search(r"/api/(scopes/[^/]+/)?docs/", request.url):
            self.requests.append(request)

    def follow(self, link) -> str:
        """Click a link that opens a page of its own; returns the text of that page."""
        with self.page.expect_popup() as popup:
            link.click()
        popup.value.wait_for_load_state()
        text = popup.value.inner_text("body")
        self.requests.append(SimpleNamespace(url=popup.value.url, response=None))
        popup.value.close()
        return text

    def bodies(self):
        """The address and content of every answer the page itself got."""
        return [(r.url, r.response().body()) for r in self.requests if r.response]

    def open(self, doc="doc", marker=None):
        self.page.goto(f"{self.site.url}/?doc={doc}")
        self.wait_for_text(f"First words of {marker}." if marker else "First words")
        return self

    def wait_for_text(self, text):
        self.page.locator("[data-search-root]").get_by_text(text).first.wait_for()

    def scroll_to_end(self):
        self.page.evaluate("window.dispatchEvent(new CustomEvent('paradoc:reveal', {detail: {all: true}}))")
        last = self.page.locator('section[data-section-index="%d"]:not([data-section-placeholder])' % LAST)
        last.wait_for()
        last.scroll_into_view_if_needed()
        self.page.locator('[id="fig:photo"]').scroll_into_view_if_needed()

    def switch_to_interactive(self, element_id):
        box = self.page.locator("div.group.relative", has=self.page.locator(f'[id="{element_id}"]'))
        # A plot or table loses its own id when it becomes interactive.
        box.evaluate("(box, id) => box.setAttribute('data-test-box', id)", element_id)
        box = self.page.locator(f'[data-test-box="{element_id}"]')
        box.scroll_into_view_if_needed()
        box.hover()
        box.get_by_role("button", name="Interactive", exact=True).click()
        return box

    def open_file_list(self):
        self.page.get_by_role("button", name="Account and options").click()
        self.page.get_by_role("menuitem", name=re.compile("files", re.I)).click()

    def close_file_list(self):
        self.page.keyboard.press("Escape")

    def read_everything(self, marker):
        """Use every kind of thing that loads something."""
        page = self.page
        assert self.follow(page.get_by_role("link", name="The note")) == f"Note of {marker}"

        self.scroll_to_end()
        self.wait_for_text(f"Last words of {marker}.")
        self.switch_to_interactive("fig:wave").get_by_text(f"Plot of {marker}").wait_for()
        self.switch_to_interactive("tbl:sizes").get_by_text(f"Data table of {marker}").wait_for()
        for figure in ("fig:cad", "fig:fea"):
            self.switch_to_interactive(figure).locator("canvas, .ada-viewer-fallback").first.wait_for()

        self.open_file_list()
        self.follow(page.get_by_role("link", name="files/odd #1.txt"))
        self.close_file_list()
        page.wait_for_load_state("networkidle")
        page.wait_for_function(
            "() => [...document.querySelectorAll('[data-search-root] img')].every(i => i.complete && i.naturalWidth)"
        )

    def paths(self, start=0) -> Counter:
        """What was requested below the document's address, without the query."""
        return Counter(
            re.sub(r"^/api/(scopes/[^/]+/)?docs/[^/]+", "", urlsplit(r.url).path) for r in self.requests[start:]
        )

    def versions(self, start=0) -> set:
        """The versions that the requests name; None for a request without one. The manifest's are left out."""
        return {
            parse_qs(urlsplit(r.url).query).get("version", [None])[0]
            for r in self.requests[start:]
            if not urlsplit(r.url).path.endswith("/manifest")
        }

    def alert(self):
        return self.page.get_by_test_id("version-gone")


def _everything(page) -> set:
    """What `read_everything` requests."""
    paths = {
        "/manifest",
        *(f"/sections/{i}" for i in range(LAST + 1)),
        "/plots-index",
        "/plots/wave/figure",
        "/tables",
        "/presets",
        "/manifest/files",
        "/files/note.txt",
        "/files/files/odd%20%231.txt",
        "/files/raw.png",
        "/files/photo.png%3Fv%3Dabc",
        "/files/wave.png%3Fv%3Dabc",
        "/3d/cad/meta",
        "/3d/cad/poster",
        "/3d/cad/blob",
        "/3d/fea/meta",
        "/3d/fea/poster",
        "/3d/fea/fea/fea.manifest.json",
    }
    # Where the browser has no WebGPU the viewer shows the poster, and doesn't get to the mesh.
    if page.evaluate("async () => !!(navigator.gpu && await navigator.gpu.requestAdapter())"):
        paths |= {"/3d/fea/fea/mesh.glb", "/3d/fea/fea/fields/u.bin"}
    return paths


@pytest.fixture
def reader(page, site):
    return Reader(page, site)


# ---------------- one version ----------------


def test_an_open_page_stays_on_its_version(site, reader):
    first = site.publish(1)
    reader.open(marker="marker-1")
    site.publish(2)

    reader.read_everything("marker-1")

    assert set(reader.paths()) == _everything(reader.page)
    assert reader.versions() == {first}
    assert "version=" not in reader.requests[0].url and reader.paths()["/manifest"] == 1
    assert not [url for url, body in reader.bodies() if b"marker-2" in body]
    assert "marker-2" not in reader.page.inner_text("body")
    assert not reader.alert().is_visible()


@pytest.mark.parametrize("hidden", [False, True], ids=["no version", "header hidden"])
def test_without_a_version_no_request_names_one(site, reader, hidden):
    if hidden:
        site.publish(1)

        def without_header(route):
            answer = route.fetch()
            headers = {k: v for k, v in answer.headers.items() if k != "x-paradoc-version"}
            route.fulfill(response=answer, headers=headers)

        reader.page.route("**/manifest", without_header)
    else:
        site.publish_file_by_file(1)
    reader.open(marker="marker-1")
    reader.read_everything("marker-1")

    assert set(reader.paths()) == _everything(reader.page)
    assert reader.versions() == {None}
    queries = {(path := urlsplit(r.url)).path.rsplit("/", 1)[-1]: path.query for r in reader.requests}
    assert {name for name, query in queries.items() if query} == {"blob"}
    assert re.fullmatch("v=[0-9a-f]{64}", queries["blob"])


def test_every_opening_takes_the_live_version(site, reader):
    first = site.publish(1)
    other = site.publish(5, doc="other")
    page = reader.page
    reader.open(marker="marker-1")
    second = site.publish(2)

    at = len(reader.requests)
    page.get_by_test_id("brand-home").click()
    page.locator('button:has-text("other")').first.click()
    reader.wait_for_text("First words of marker-5.")
    reader.scroll_to_end()
    reader.switch_to_interactive("fig:wave").get_by_text("Plot of marker-5").wait_for()
    assert reader.versions(at) == {other}

    # Back to the first document, by way of the start page.
    at = len(reader.requests)
    page.go_back()
    page.go_back()
    reader.wait_for_text("First words of marker-2.")
    reader.scroll_to_end()
    reader.switch_to_interactive("fig:wave").get_by_text("Plot of marker-2").wait_for()
    assert reader.versions(at) == {second}
    assert first != second


def test_a_slow_answer_to_an_earlier_opening_changes_nothing(site, reader):
    site.publish(1)
    page = reader.page
    held = []

    def hold_the_first(route):
        answer = route.fetch()
        if held:
            route.fulfill(response=answer)
        else:
            held.append(SimpleNamespace(route=route, answer=answer))

    page.route("**/manifest", hold_the_first)
    page.goto(f"{site.url}/?doc=doc")
    page.wait_for_function("() => document.body.innerText.includes('Waiting for document')")
    while not held:
        page.wait_for_timeout(20)
    second = site.publish(2)
    page.get_by_test_id("brand-home").click()
    page.locator('button:has-text("doc")').first.click()
    reader.wait_for_text("First words of marker-2.")

    held[0].route.fulfill(response=held[0].answer)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(300)
    at = len(reader.requests)
    reader.read_everything("marker-2")
    assert reader.versions(at) == {second}


# ---------------- what the browser stores ----------------


def _stored(page) -> dict:
    """The keys in the browser's database, by store."""
    return page.evaluate(
        """() => new Promise((resolve, reject) => {
            const open = indexedDB.open('paradoc-cache')
            open.onerror = () => reject(open.error)
            open.onsuccess = () => {
                const db = open.result, out = {}, names = [...db.objectStoreNames]
                const tx = db.transaction(names)
                for (const name of names) {
                    const keys = tx.objectStore(name).getAllKeys()
                    keys.onsuccess = () => { out[name] = keys.result }
                }
                tx.oncomplete = () => { db.close(); resolve(out) }
            }
        })"""
    )


def _open_model(reader):
    """Show the model in the last chapter; returns the answers to the requests for its content."""
    at = len(reader.requests)
    reader.scroll_to_end()
    reader.switch_to_interactive("fig:cad").locator("canvas, .ada-viewer-fallback").first.wait_for()
    reader.page.wait_for_load_state("networkidle")
    return [r.response() for r in reader.requests[at:] if urlsplit(r.url).path.endswith("/blob")]


def test_two_versions_in_one_browser_each_get_their_own_data(site, context):
    versions = [site.publish(1)]
    old = Reader(context.new_page(), site).open(marker="marker-1")
    (blob,) = _open_model(old)
    assert b"marker-1" in blob.body()

    versions.append(site.publish(2))
    new = Reader(context.new_page(), site).open(marker="marker-2")
    new.read_everything("marker-2")
    old.read_everything("marker-1")
    assert (old.versions(), new.versions()) == ({versions[0]}, {versions[1]})
    for reader, other in ((old, b"marker-2"), (new, b"marker-1")):
        assert not [url for url, body in reader.bodies() if other in body]

    # Loaded again, the first page takes what is live, whatever it had stored.
    at = len(old.requests)
    old.page.reload()
    old.wait_for_text("First words of marker-2.")
    old.read_everything("marker-2")
    assert old.versions(at) == {versions[1]}
    assert "marker-1" not in old.page.inner_text("body")


def test_the_browser_keeps_no_model_of_every_version(site, reader):
    page = reader.page
    for n in range(1, 4):
        # Once under the same key with other content, once under a key of its own.
        site.publish(n, model_key="cad" if n < 3 else "other")
        reader.open(marker=f"marker-{n}")
        assert [res.status for res in _open_model(reader)] == [200]
        stored = _stored(page)
        assert len(stored["three_d_blob"]) == len(stored["three_d_meta"]) == 1, stored
        # Two days pass from one version to the next: the server has removed the one before by then.
        page.add_init_script(f"Date.now = (now => () => now() + {2 * DAY_MS})(Date.now)")


def test_an_unchanged_model_is_not_downloaded_again_in_a_new_version(site, reader):
    model = _glb("unchanged")
    site.publish(1, model=model)
    reader.open(marker="marker-1")
    assert [res.status for res in _open_model(reader)] == [200]
    site.publish(2, model=model)
    reader.open(marker="marker-2")
    assert [res.status for res in _open_model(reader)] == [304]


# ---------------- a version that is gone ----------------


def test_a_version_that_is_gone_is_said_once_and_the_button_loads_the_live_one(site, reader):
    page = reader.page
    first = site.publish(1)
    reader.open(marker="marker-1")
    page.wait_for_load_state("networkidle")
    second = site.publish(2)
    site.remove(first)

    reader.scroll_to_end()
    reader.alert().wait_for()
    # What was loaded stays; what can't load any more says why.
    reader.wait_for_text("Last words of marker-1.")
    reader.wait_for_text(f"Photo of marker-1: {GONE}")
    reader.wait_for_text(f"3D model cad: {GONE}")
    reader.switch_to_interactive("fig:wave").get_by_text(GONE).wait_for()
    cad = reader.switch_to_interactive("fig:cad")
    cad.get_by_text("Error loading 3D view").wait_for()
    assert cad.get_by_text(GONE).count() == 2
    reader.open_file_list()
    page.get_by_text(f"Could not load file list: {GONE}").wait_for()
    reader.close_file_list()
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(500)
    assert "not found" not in page.locator("[data-search-root]").inner_text()
    assert reader.alert().count() == 1
    assert reader.alert().inner_text().count(GONE) == 1
    # Nothing loads the document anew by itself.
    assert reader.paths()["/manifest"] == 1
    assert reader.versions() == {first}

    at = len(reader.requests)
    reader.alert().get_by_role("button").click()
    reader.wait_for_text("First words of marker-2.")
    reader.alert().wait_for(state="detached")
    reader.read_everything("marker-2")
    assert reader.versions(at) == {second}
    assert reader.paths(at)["/manifest"] == 1
    shown = page.inner_text("body")
    assert "marker-2" in shown and "marker-1" not in shown and GONE not in shown


def test_a_chapter_of_a_version_that_is_gone_says_so(site, reader):
    first = site.publish(1)

    def publish_after_the_manifest(route):
        answer = route.fetch()
        if first is not None and answer.headers["x-paradoc-version"] == first:
            site.publish(2)
            site.remove(first)
        route.fulfill(response=answer)

    reader.page.route("**/manifest", publish_after_the_manifest)
    reader.page.goto(f"{site.url}/?doc=doc")
    reader.alert().wait_for()
    reader.wait_for_text(f"First: {GONE}")
    assert reader.paths()["/manifest"] == 1
    reader.alert().get_by_role("button").click()
    reader.wait_for_text("First words of marker-2.")
    assert not reader.alert().is_visible()


def test_the_text_stays_when_the_document_can_not_be_loaded_again(site, reader):
    site.publish(1)
    reader.open(marker="marker-1")
    site.delete()
    reader.scroll_to_end()
    button = reader.alert().get_by_role("button")
    button.click()
    reader.alert().get_by_text("could not be loaded again").wait_for()
    reader.wait_for_text("Last words of marker-1.")

    site.publish(2)
    button.click()
    reader.wait_for_text("First words of marker-2.")
    assert not reader.alert().is_visible()
