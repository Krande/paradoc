"""The headers that say what the reader's page may run, and what a document's file may do on its own."""

import base64
import hashlib

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.serve import create_app  # noqa: E402
from paradoc.serve.headers import page_policy  # noqa: E402

PAGE = """<!doctype html><html><head><!-- <script>not a script</script> -->
<script>
  one(1 < 2 && "<b>&amp;")\r
</script><script src="/config.js"></script>
<script type="module">two()</script></head><body></body></html>"""


def _source(script: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"


def _directives(policy: str) -> dict[str, list[str]]:
    return {name: values for name, *values in (part.split() for part in policy.split(";"))}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("PARADOC_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("PARADOC_DATABASE_URL", raising=False)
    files = tmp_path / "store" / "shared" / "doc" / "files"
    files.mkdir(parents=True)
    write_manifest(files.parent, doc_id="doc")
    for name in ("a.svg", "a.html", "a.png", "a.pdf", "a.js", "a.unknown"):
        (files / name).write_bytes(b"content")
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_bytes(PAGE.encode())
    (site / "app.js").write_text("app()")
    return TestClient(create_app(doc_store=LocalDocStore(tmp_path / "store"), static_dir=site))


def test_the_page_names_its_own_inline_scripts(client):
    for path in ("/", "/index.html", "/any/address?doc=doc"):
        policy = _directives(client.get(path).headers["content-security-policy"])
        sources = policy["script-src"]
        assert [s for s in sources if s.startswith("'sha256-")] == [
            _source('\n  one(1 < 2 && "<b>&amp;")\n'),
            _source("two()"),
        ]
        assert "'self'" in sources and "'unsafe-inline'" not in sources
        assert (policy["object-src"], policy["base-uri"]) == (["'none'"], ["'self'"])
        # Sign-in, plots, styles and pages that embed the reader need what is not limited here.
        assert set(policy) == {"script-src", "worker-src", "object-src", "base-uri"}
    assert "content-security-policy" not in client.get("/app.js").headers


def test_the_policy_follows_the_page():
    assert page_policy(b"<script>one()</script>") != page_policy(b"<script>two()</script>")


@pytest.mark.parametrize("base", ["/api/docs/doc", "/api/scopes/shared/docs/doc"])
def test_a_file_of_a_document_is_a_page_without_scripts(client, base):
    for name, media_type in [
        ("a.svg", "image/svg+xml"),
        ("a.html", "text/html"),
        ("a.png", "image/png"),
        ("a.unknown", "application/octet-stream"),
    ]:
        res = client.get(f"{base}/files/{name}")
        assert (res.status_code, res.content) == (200, b"content")
        assert res.headers["content-type"].partition(";")[0] == media_type
        assert res.headers["x-content-type-options"] == "nosniff"
        policy = _directives(res.headers["content-security-policy"])
        assert policy["sandbox"] == [] and policy["default-src"] == ["'none'"]
        assert "script-src" not in policy


def test_a_pdf_has_no_sandbox_and_a_script_is_text(client):
    pdf = client.get("/api/docs/doc/files/a.pdf")
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in pdf.headers
    script = client.get("/api/docs/doc/files/a.js")
    assert script.headers["content-type"] == "text/plain; charset=utf-8"
    assert script.content == b"content"


def test_errors_have_the_headers_too(client):
    res = client.get("/api/docs/doc/files/none.svg")
    assert res.status_code == 404
    assert res.headers["x-content-type-options"] == "nosniff"
