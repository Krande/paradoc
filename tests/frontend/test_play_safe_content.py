"""The reader draws only safe HTML from a document, served by ``paradoc serve`` and as a static export.

Active content (scripts, handlers, script addresses) of a document runs nowhere; what documents ordinarily
hold, and every kind of plot, works, with no violation of the served page's Content-Security-Policy.
"""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import re
import shutil
import struct
import threading
import time

import pytest
from playwright.sync_api import expect

from paradoc import OneDoc
from paradoc.db import PlotData, TableData, ThreeDData, dataframe_to_table_data

Image = pytest.importorskip("PIL.Image")
pd = pytest.importorskip("pandas")

RUN = "window.ran=1"

ACTIVE = f"""# First

Inline <img src="none.png" onerror="{RUN}"> and `<svg onload="{RUN}"><path/></svg>`{{=html}} words.

<img src="none.png" onerror="{RUN}">

```{{=html}}
<script>{RUN}</script>
<iframe srcdoc="<script>parent.ran=1</script>"></iframe>
<details open ontoggle="{RUN}"><summary>Summary</summary><a href="javascript:{RUN}">raw link</a></details>
<div style="position:fixed;inset:0;color:red" class="fixed inset-0">Raw box</div>
```

[script link](javascript:{RUN}) and [other link](https://example.org/){{href="javascript:{RUN}" onclick="{RUN}"}}

![picture](none.png){{onerror="{RUN}" srcset="javascript:{RUN}"}}

[span]{{onmouseover="{RUN}" dangerouslySetInnerHTML="x" style="position:fixed;color:red"}} and `code`{{onclick="{RUN}"}}

::: {{#box onclick="{RUN}" children="x"}}
Div text
:::

\\newpage

Some \\emph{{tex}} words, `\\hfill`{{=latex}} and `<w:br/>`{{=openxml}}.

# Last {{onclick="{RUN}"}}

Last words.
"""

NORMAL = """# First

Inline $x^2$, a line<br>break and a note^[The note.].

$$ y = \\frac{a}{b} $$

```{=html}
<details><summary>More</summary><p>H<sub>2</sub>O and m<sup>2</sup></p></details>
<div style="text-align: center" id="centred">Centred</div>
<table><tr><td colspan="2" align="right">Wide</td></tr></table>
```

[Styled]{style="color: rgb(1, 2, 3)"} text and ![picture](images/a.png){width=30px}.

| Name | Size |
|------|------|
| a    | 3    |
| b    | 1    |

: A table {#tbl:sizes}

"""

XY = {"x": [1, 2, 3], "y": [3, 1, 2]}
XYZ = {**XY, "z": [1, 3, 2]}
GRID = [[1, 2, 3], [2, 4, 1], [3, 1, 2]]
# Every trace type drawn with WebGL, next to one in SVG.
TRACES = {
    "scatter": XY,
    "scattergl": {**XY, "mode": "lines+markers", "fill": "tozeroy"},
    "scatterpolargl": {"r": [1, 2, 3], "theta": [0, 90, 200], "mode": "markers"},
    "splom": {"dimensions": [{"label": "a", "values": [1, 2, 3]}, {"label": "b", "values": [3, 1, 2]}]},
    "parcoords": {"line": {"color": [1, 2]}, "dimensions": [{"label": "a", "values": [1, 2]}, {"values": [2, 1]}]},
    "scatter3d": XYZ,
    "surface": {"z": GRID},
    "mesh3d": {"x": [0, 1, 0, 0], "y": [0, 0, 1, 0], "z": [0, 0, 0, 1]},
    "isosurface": {
        "x": [0, 0, 0, 0, 1, 1, 1, 1],
        "y": [0, 1, 0, 1, 0, 1, 0, 1],
        "z": [1, 1, 0, 0, 1, 1, 0, 0],
        "value": [1, 2, 3, 4, 5, 6, 7, 8],
        "isomin": 2,
        "isomax": 6,
    },
}


def _triangle_glb() -> bytes:
    points = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    accessor = {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [1, 1, 0]}
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [accessor],
        "bufferViews": [{"buffer": 0, "byteLength": len(points)}],
        "buffers": [{"byteLength": len(points)}],
    }
    text = json.dumps(gltf).encode()
    text += b" " * (-len(text) % 4)
    chunks = struct.pack("<I4s", len(text), b"JSON") + text + struct.pack("<I4s", len(points), b"BIN\0") + points
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks


@pytest.fixture
def write_doc(tmp_path):
    def _write(text: str) -> OneDoc:
        main = tmp_path / "doc" / "00-main"
        (main / "images").mkdir(parents=True)
        Image.new("RGB", (40, 30), (255, 0, 0)).save(main / "images" / "a.png")
        (main / "none.png").write_text("no picture")  # a missing file would fail the build
        (main / "text.md").write_text(text, encoding="utf-8")
        return OneDoc(tmp_path / "doc", work_dir=tmp_path / "work")

    return _write


@pytest.fixture
def start(tmp_path):
    """Serve a document one way or the other; returns the reader's address."""
    stop = []

    def _static(one: OneDoc) -> str:
        assert one.export_static(tmp_path / "site")
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path / "site"))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        stop.append(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}/index.html"

    def _served(one: OneDoc) -> str:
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
        stop.append(lambda: (setattr(server, "should_exit", True), thread.join(timeout=5)))
        deadline = time.time() + 10
        while not server.started:
            assert time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/?doc=Doc"

    yield {"static": _static, "served": _served}
    for end in stop:
        end()


def _open(context, url: str):
    """Open the reader; returns the page and what it reports: errors and policy violations."""
    problems: list[str] = []
    context.add_init_script(
        "addEventListener('securitypolicyviolation', e =>"
        " console.error(['policy:', e.violatedDirective, e.blockedURI, e.sourceFile, e.lineNumber].join(' ')))"
    )
    page = context.new_page()
    page.set_default_timeout(15000)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("console", lambda m: problems.append(m.text) if "policy" in m.text.lower() else None)
    page.goto(url)
    page.locator("[data-search-root] h1").first.wait_for()
    return page, problems


@pytest.mark.parametrize("how", ["static", "served"])
def test_active_content_of_a_document_does_not_run(write_doc, start, context, how):
    page, problems = _open(context, start[how](write_doc(ACTIVE)))
    reader = page.locator("[data-search-root]")
    reader.get_by_text("Last words.").wait_for()

    # The text of everything is there, but nothing to run it, and no raw LaTeX or OpenXML.
    for text in ("Summary", "raw link", "Raw box", "script link", "other link", "span", "code", "Div text"):
        assert reader.get_by_text(text, exact=True).first.is_visible(), text
    assert "\\" not in reader.inner_text()
    active = """root => [...root.querySelectorAll('*')].filter(e => /^(script|iframe)$/i.test(e.tagName) ||
        e.getAttributeNames().some(n => n.startsWith('on') || /javascript:/.test(e.getAttribute(n)))
    ).map(e => e.outerHTML)"""
    assert reader.evaluate(active) == []
    assert reader.get_by_text("other link").get_attribute("href") == "https://example.org/"
    for text in ("Raw box", "span"):
        look = reader.get_by_text(text, exact=True).evaluate("e => [getComputedStyle(e).position, e.style.color]")
        assert look == ["static", "red"]

    for text in ("script link", "raw link", "span", "code", "Div text"):
        reader.get_by_text(text, exact=True).first.click()
    reader.locator("h1").last.click()
    page.wait_for_timeout(300)
    assert page.evaluate("window.ran") is None
    assert problems == [], problems


@pytest.mark.parametrize("how", ["static", "served"])
def test_a_normal_document_works(write_doc, start, context, tmp_path, how):
    figures = "".join(f"![Plot {kind}](images/a.png){{#fig:{kind}}}\n\n" for kind in TRACES)
    figures += "![Model](images/a.png){#fig:model data-3d-key=model}\n\n"
    one = write_doc(NORMAL + figures)
    df = pd.DataFrame({"Name": ["a", "b"], "Size": [3, 1]})
    table: TableData = dataframe_to_table_data(key="sizes", df=df, caption="A table", show_index=False)
    one.db_manager.add_table(table)
    for kind, trace in TRACES.items():
        figure = {"data": [{"type": kind, **trace}], "layout": {"title": {"text": f"Title {kind}"}}}
        one.db_manager.add_plot(PlotData(key=kind, plot_type="plotly", data=figure, caption=kind))
    glb = _triangle_glb()
    model_path = "assets/3d/model.glb"
    (one.dist_dir / model_path).parent.mkdir(parents=True, exist_ok=True)
    (one.dist_dir / model_path).write_bytes(glb)
    sha256 = hashlib.sha256(glb).hexdigest()
    row = ThreeDData(key="model", glb_path=model_path, sha256=sha256, size=len(glb), source_type="test")
    one.db_manager.add_three_d(row)

    url = start[how](one)
    if how == "served":  # compiling empties the folder first
        served = tmp_path / "store" / "shared" / "Doc" / model_path
        served.parent.mkdir(parents=True, exist_ok=True)
        served.write_bytes(glb)
    page, problems = _open(context, url)
    reader = page.locator("[data-search-root]")

    expect(reader.locator(".katex")).to_have_count(2)
    expect(reader.locator("[role=doc-footnote]")).to_contain_text("The note.")
    more = reader.locator("details")
    assert not more.locator("p").is_visible()
    more.locator("summary").click()
    assert more.locator("p").is_visible()
    assert more.locator("sub, sup").all_inner_texts() == ["2", "2"]
    assert reader.locator("p br").count() == 1
    assert reader.locator("#centred").evaluate("e => getComputedStyle(e).textAlign") == "center"
    assert reader.locator("td[colspan='2'][align=right]").count() == 1
    assert reader.get_by_text("Styled").evaluate("e => getComputedStyle(e).color") == "rgb(1, 2, 3)"
    page.wait_for_function("() => [...document.images].some(i => i.width === 30 && i.naturalWidth === 40)")

    # The theme switch: the inline script of the page applies the stored theme before the reader starts.
    page.evaluate("localStorage.setItem('paradoc-theme', 'dark')")
    page.reload()
    reader.locator("h1").first.wait_for()
    assert page.evaluate("document.documentElement.classList.contains('dark')")

    def interactive(figure):
        figure.scroll_into_view_if_needed()
        figure.hover()
        figure.get_by_role("button", name="Interactive", exact=True).click()

    groups = reader.locator("div.relative.group")
    interactive(groups.filter(has=page.locator("table")).first)
    header = reader.locator("thead span", has_text=re.compile("^Size$"))
    header.click()
    rows = reader.locator("tbody tr").filter(has_text=re.compile("^[ab][13]$"))
    assert rows.all_inner_texts() == ["b\t1", "a\t3"]
    reader.get_by_placeholder("Filter Name...").fill("a")
    assert rows.all_inner_texts() == ["a\t3"]

    for kind in TRACES:
        interactive(groups.filter(has=page.locator(f"[id='fig:{kind}']")))
        plot = reader.locator(".js-plotly-plot").last
        plot.wait_for()
        expect(plot).to_contain_text(f"Title {kind}")
        page.wait_for_function("e => e._fullData.length === 1 && e.calcdata", arg=plot.element_handle())
        assert plot.evaluate("e => e._fullData[0].type") == kind
        if kind != "scatter":
            assert plot.locator("canvas").count() > 0, kind
        assert "WebGL is not supported" not in plot.inner_text()

    model = groups.filter(has=page.locator("[id='fig:model']"))
    interactive(model)
    # A canvas, or the viewer's own fallback where the browser has no WebGPU.
    model.locator("canvas, .ada-viewer-fallback").first.wait_for()
    page.wait_for_timeout(500)
    assert problems == [], problems


def test_a_file_of_a_document_opened_on_its_own_runs_nothing(write_doc, start, context, tmp_path):
    url = start["served"](write_doc("# First\n\nText.\n")).partition("?")[0]
    files = tmp_path / "store" / "shared" / "Doc" / "files"
    files.mkdir(exist_ok=True)
    script = f"<script>{RUN}</script>"
    (files / "page.html").write_text(f"<body><p style='color:red'>Page</p>{script}", encoding="utf-8")
    svg = f"<svg xmlns='http://www.w3.org/2000/svg' width='20' height='10' onload='{RUN}'>{script}</svg>"
    (files / "a.svg").write_text(svg, encoding="utf-8")
    (files / "a.js").write_text(RUN, encoding="utf-8")
    (files / "a.zip").write_bytes(b"PK")
    base = f"{url}api/docs/Doc/files"

    page = context.new_page()
    for name in ("page.html", "a.svg"):
        page.goto(f"{base}/{name}")
        assert page.evaluate("[window.ran, window.origin]") == [None, "null"], name
    page.goto(f"{base}/page.html")
    assert page.locator("p").evaluate("e => getComputedStyle(e).color") == "rgb(255, 0, 0)"

    # The reader's page takes no script from there, and shows and downloads files as before.
    page.goto(url)
    load = """([tag, name, value]) => new Promise(done => {
        const e = document.createElement(tag)
        e.onload = () => done('loaded'); e.onerror = () => done('failed')
        e[name] = value; document.body.append(e) })"""
    assert page.evaluate(load, ["script", "src", f"{base}/a.js"]) == "failed"
    assert page.evaluate("window.ran") is None
    assert page.evaluate(load, ["img", "src", f"{base}/a.svg"]) == "loaded"
    with page.expect_download() as download:
        page.evaluate("url => { location.href = url }", f"{base}/a.zip")
    assert download.value.path().read_bytes() == b"PK"


def test_the_sign_in_token_goes_to_the_own_server_only(write_doc, start, context):
    """An image address of another server is fetched without the token, whatever its path."""
    text = "# First\n\n![a](https://other.invalid/api/docs/x/files/a.png) and ![b](images/a.png)\n"
    url = start["served"](write_doc(text))
    config = 'window.__PARADOC_CONFIG__ = {"transport": "rest", "apiBase": "", "authEnabled": true, "authIssuer": "x"}'
    context.route("**/config.js", lambda r: r.fulfill(body=config, content_type="application/javascript"))
    context.route(
        "**/x/.well-known/openid-configuration", lambda r: r.fulfill(json={"token_endpoint": "https://idp.invalid/t"})
    )
    cors = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*"}
    token = {"access_token": "a.e30.b", "expires_in": 3600}
    context.route("https://idp.invalid/t", lambda r: r.fulfill(json=token, headers=cors))
    sent = []

    def other(route):
        sent.append((route.request.method, route.request.headers.get("authorization")))
        route.fulfill(status=200, body="", headers=cors)

    context.route("https://other.invalid/**", other)
    context.add_init_script("sessionStorage.setItem('paradoc-oidc-refresh', 'r')")
    page = context.new_page()
    own = []
    page.on("request", lambda r: own.append(r.headers.get("authorization")) if "/images" in r.url else None)
    page.goto(url)
    page.locator("[data-search-root] img").nth(1).wait_for()
    page.wait_for_function("() => [...document.images].some(i => i.naturalWidth === 40)")
    assert sent and all(authorization is None for _, authorization in sent)
    assert "Bearer a.e30.b" in own
