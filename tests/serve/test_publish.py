"""``paradoc publish`` checks every file against the server's limit first, and sends from disk."""

from __future__ import annotations

import json
import threading
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

typer = pytest.importorskip("typer")

from typer.testing import CliRunner  # noqa: E402

import paradoc  # noqa: E402
from paradoc.cli import publish as publish_module  # noqa: E402

MB = 1024 * 1024


class Receiver:
    """A server that notes what it gets. ``info`` is its answer to /api/info, None for a 404."""

    def __init__(self):
        self.info = None
        self.refusal = None
        self.got = {}
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                known = self.path == "/api/info" and receiver.info is not None
                self._answer(200 if known else 404, receiver.info if known else b"{}")

            def do_PUT(self):
                left = size = int(self.headers["Content-Length"])
                while left:
                    left -= len(self.rfile.read(min(left, 64 * 1024)))
                receiver.got[self.path.partition("/bundle/")[2]] = size
                self._answer(*(receiver.refusal or (200, b"{}")))

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def receiver():
    receiver = Receiver()
    yield receiver
    receiver.server.shutdown()
    receiver.server.server_close()


@pytest.fixture
def publish(receiver, tmp_path, monkeypatch):
    """Publish a bundle with files of the given sizes."""
    bundle = tmp_path / "bundle"

    class FakeDoc:
        def __init__(self, source_dir, work_dir):
            self.build_dir = bundle

        def compile(self, *args, **kwargs):
            pass

    def run(**sizes):
        for name, size in {"manifest.json": 2, **sizes}.items():
            path = bundle / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as fh:
                fh.truncate(size)
        return CliRunner().invoke(cli, [str(source), "--doc-id", "doc"])

    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setattr(paradoc, "OneDoc", FakeDoc)
    monkeypatch.setenv("PARADOC_VIEWER_URL", receiver.url)
    monkeypatch.setenv("PARADOC_VIEWER_TOKEN", "paradoc_x")
    cli = typer.Typer()
    cli.command()(publish_module.publish)
    return run


def test_nothing_is_sent_when_a_file_is_over_the_limit(receiver, publish):
    receiver.info = json.dumps({"max_upload_bytes": 10 * MB}).encode()
    res = publish(assets__a=10 * MB + 1, assets__b=11 * MB, assets__c=10 * MB)
    assert res.exit_code == 1
    assert "at most 10 MB" in res.output
    assert "assets/a: 10.0 MB" in res.output and "assets/b: 11.0 MB" in res.output
    assert "assets/c" not in res.output
    assert receiver.got == {}


def test_files_up_to_the_limit_are_sent_the_manifest_first(receiver, publish):
    receiver.info = json.dumps({"max_upload_bytes": 10 * MB}).encode()
    res = publish(assets__a=10 * MB, empty=0)
    assert res.exit_code == 0, res.output
    assert list(receiver.got.items()) == [("manifest.json", 2), ("assets/a", 10 * MB), ("empty", 0)]


@pytest.mark.parametrize("info", [None, b"{}", b"<html>", b"[]", b'{"max_upload_bytes": "9"}'])
def test_a_server_that_does_not_tell_its_limit_has_8_mb(receiver, publish, info):
    receiver.info = info
    assert publish(a=8 * MB).exit_code == 0
    receiver.got.clear()
    res = publish(a=8 * MB + 1)
    assert res.exit_code == 1
    assert "at most 8 MB" in res.output
    assert receiver.got == {}


def test_a_server_that_is_not_there_is_named(receiver, publish):
    receiver.server.shutdown()
    receiver.server.server_close()
    res = publish()
    assert res.exit_code == 1
    assert receiver.url in res.output and "can't be reached" in res.output


def test_a_refusal_by_a_proxy_is_told_apart(receiver, publish):
    receiver.refusal = (413, b"<html>Request Entity Too Large</html>")
    res = publish(a=3 * MB)
    assert res.exit_code == 1
    assert "manifest.json" in res.output and "413" in res.output and "proxy" in res.output


def test_a_file_is_not_held_in_memory(receiver, tmp_path):
    path = tmp_path / "a"
    with path.open("wb") as fh:
        fh.truncate(50 * MB)
    tracemalloc.start()
    try:
        publish_module._put(f"{receiver.url}/bundle/a", "paradoc_x", path, "a")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert receiver.got == {"a": 50 * MB}
    assert peak < 5 * MB
