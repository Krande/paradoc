"""Security headers of ``paradoc serve``: what the reader's page may run, and what a document's file may do.

The reader's page gets a Content-Security-Policy that names the scripts it may run. It limits nothing else
(connections, styles, images, frames), as sign-in, plots and pages that embed the reader need those.

Everything under ``/api/`` can come from a published document. Such a response can be fetched, embedded and
downloaded as before, but opened as a page of its own it runs no script and has no access to the reader's origin.
"""

import base64
import hashlib
from functools import lru_cache
from html.parser import HTMLParser

# The page of a file opened on its own: no script, no origin; an SVG or HTML file keeps its look.
DOCUMENT_FILE_POLICY = (
    "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self' data:; font-src data:; "
    "style-src 'unsafe-inline'"
)


class _InlineScripts(HTMLParser):
    """Collects the text of every ``<script>`` without a ``src``."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts: list[list[str]] = []
        self._inside = False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and "src" not in dict(attrs):
            self.scripts.append([])
            self._inside = True

    def handle_endtag(self, tag):
        if tag == "script":
            self._inside = False

    def handle_data(self, data):
        if self._inside:
            self.scripts[-1].append(data)


@lru_cache(maxsize=4)
def page_policy(html: bytes) -> str:
    """The Content-Security-Policy of a page of the reader, with the hash of each of its inline scripts.

    ``blob:`` is for plotly, the 3D viewer's module and the worker, which the reader carries as text.
    ``'unsafe-eval'`` is for plotly's WebGL traces and the 3D viewer's WebAssembly glue, which build functions
    at run time. It lets scripts that already run do so; it does not let a document bring one.
    """
    parser = _InlineScripts()
    # A browser hashes the script as it reads it, with every line ending as "\n".
    parser.feed(html.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n"))
    parser.close()
    hashes = [base64.b64encode(hashlib.sha256("".join(s).encode()).digest()).decode() for s in parser.scripts]
    scripts = " ".join(["'self'", *(f"'sha256-{h}'" for h in hashes), "'unsafe-eval'", "blob:"])
    return f"script-src {scripts}; worker-src 'self' blob:; object-src 'none'; base-uri 'self'"


class DocumentFileHeaders:
    """ASGI middleware that adds the headers for a document's files to every ``/api/`` response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = [(k.lower(), v) for k, v in message.get("headers", [])]
                content_type = dict(headers).get(b"content-type", b"").partition(b";")[0].strip().lower()
                if b"javascript" in content_type or b"ecmascript" in content_type:
                    # The page's policy allows scripts from its own server; a document's file is not one.
                    headers = [(k, b"text/plain; charset=utf-8" if k == b"content-type" else v) for k, v in headers]
                headers.append((b"x-content-type-options", b"nosniff"))
                # Browsers show no PDF under a sandbox; their PDF viewer runs apart from the page's origin.
                if content_type != b"application/pdf":
                    headers.append((b"content-security-policy", DOCUMENT_FILE_POLICY.encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
