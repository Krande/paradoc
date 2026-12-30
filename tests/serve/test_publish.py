"""``paradoc publish`` checks every file against the server's limit first, and sends from disk."""

from __future__ import annotations

import json
import socket
import tracemalloc

import pytest

typer = pytest.importorskip("typer")

from typer.testing import CliRunner  # noqa: E402

import paradoc  # noqa: E402
from paradoc.cli import publish as publish_module  # noqa: E402

MB = 1024 * 1024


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


@pytest.mark.parametrize(
    "server, reason",
    [
        ("refuses", "refused"),
        ("unknown host", ""),  # the system's own words, which differ
        ("never answers", "timed out"),
        ("no address", "unknown url type"),
    ],
)
def test_a_server_that_cannot_be_reached_is_named_before_the_build(receiver, publish, monkeypatch, server, reason):
    monkeypatch.setattr(paradoc, "OneDoc", lambda *args, **kwargs: pytest.fail("the document was built"))
    if server == "never answers":
        monkeypatch.setattr(publish_module, "INFO_TIMEOUT_S", 0.3)
    monkeypatch.setenv("no_proxy", "*")  # a proxy would answer for the unknown host
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = {
            "refuses": receiver.url,
            "unknown host": "http://paradoc.invalid",
            "never answers": f"http://127.0.0.1:{silent.getsockname()[1]}",
            "no address": "paradoc.invalid",
        }[server]
        if server == "refuses":
            receiver.close()
        monkeypatch.setenv("PARADOC_VIEWER_URL", url)
        res = publish()
    assert res.exit_code == 1 and isinstance(res.exception, SystemExit)
    (line,) = res.output.splitlines()
    start = f"the server at {url} can't be reached: "
    assert line.startswith(start) and len(line) > len(start) and reason in line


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
