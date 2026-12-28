"""Uploads and downloads that go through the server a piece at a time."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

import paradoc  # noqa: E402
from paradoc.db import DbManager, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.docstore.transfer import PIECE_SIZE  # noqa: E402
from paradoc.serve import body as body_module  # noqa: E402
from paradoc.serve import create_app  # noqa: E402

MB = 1024 * 1024
GUARD_S = 20  # ends a run that would hang; no test waits for it
DATA = bytes(range(256)) * 16_000  # 4 MB
BUNDLE = "/api/scopes/shared/docs/doc/bundle"
FILE = "/api/docs/doc/files/a.bin"


def _folder(tmp_path):
    return LocalDocStore(tmp_path / "store")


def _objects(tmp_path):
    pytest.importorskip("obstore")
    from obstore.store import MemoryStore

    from paradoc.docstore.s3 import S3DocStore

    store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=tmp_path / "cache")
    store._store = MemoryStore()
    return store


@pytest.fixture(params=[_folder, _objects], ids=["folder", "objects"])
def store(request, tmp_path):
    return request.param(tmp_path)


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in ("PARADOC_AUTH_ENABLED", "PARADOC_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PARADOC_MAX_UPLOAD_MB", "8")


@pytest.fixture
def app(store):
    return create_app(doc_store=store)


@pytest.fixture
def client(app):
    return TestClient(app)


def _stored(store) -> list[str]:
    """Everything in the storage, also what no reader sees."""
    if isinstance(store, LocalDocStore):
        return sorted(p.relative_to(store.root).as_posix() for p in store.root.rglob("*") if p.is_file())
    import obstore

    return sorted(o["path"] for batch in obstore.list(store._store) for o in batch)


class Request:
    """A request to the app whose body the test hands over piece by piece."""

    def __init__(self, app, method: str, path: str, headers=()):
        self.asked = asyncio.Event()  # the app wants more of the body
        self.body = asyncio.Queue()
        self.sent = []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"test"), *headers],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
        }
        self.task = asyncio.create_task(app(scope, self._receive, self._send))

    async def _receive(self):
        self.asked.set()
        return await self.body.get()

    async def _send(self, message):
        self.sent.append(message)

    def give(self, data: bytes, more: bool = True):
        for start in range(0, len(data), 64 * 1024):
            self.body.put_nowait({"type": "http.request", "body": data[start : start + 64 * 1024], "more_body": True})
        if not more:
            self.body.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    def leave(self):
        self.body.put_nowait({"type": "http.disconnect"})

    async def answer(self):
        await asyncio.wait_for(self.task, GUARD_S)
        content = b"".join(m.get("body", b"") for m in self.sent[1:])
        return SimpleNamespace(status=self.sent[0]["status"], headers=dict(self.sent[0]["headers"]), content=content)


async def _until(condition):
    async def wait():
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), GUARD_S)


# ── Uploads ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("over", [0, 1])
def test_exactly_the_limit_is_stored_and_one_byte_more_is_not(client, store, over):
    data = (DATA * 3)[: 8 * MB + over]
    for content in (data, iter([data])):  # with a stated size and without
        res = client.put(f"{BUNDLE}/files/a.bin", content=content)
        if over:
            assert res.status_code == 413
            assert "files/a.bin" in res.json()["detail"] and "8 MB" in res.json()["detail"]
            assert _stored(store) == []
        else:
            assert res.json() == {"status": "ok", "size": len(data)}
            assert client.get(FILE).content == data
            assert _stored(store) == ["shared/doc/files/a.bin"]


@pytest.mark.parametrize("size", [1000, 3 * MB, 7 * MB], ids=str)
def test_an_upload_that_is_cut_off_leaves_nothing(app, store, size):
    async def go():
        request = Request(app, "PUT", f"{BUNDLE}/files/a.bin")
        request.give(bytes(size))
        request.leave()
        await request.answer()

    asyncio.run(go())
    assert _stored(store) == []


def test_an_upload_that_is_cut_off_leaves_the_file_before_it(app, client, store):
    assert client.put(f"{BUNDLE}/files/a.bin", content=DATA).status_code == 200

    async def go():
        request = Request(app, "PUT", f"{BUNDLE}/files/a.bin")
        request.give(bytes(3 * MB))
        await _until(request.body.empty)
        assert (await Request(app, "GET", FILE).answer()).content == DATA
        request.leave()
        await request.answer()

    asyncio.run(go())
    assert client.get(FILE).content == DATA
    assert _stored(store) == ["shared/doc/files/a.bin"]


def test_two_uploads_of_one_file_at_once_leave_one_of_them_whole(app, client, store):
    contents = [bytes([n]) * (3 * MB + n) for n in (1, 2)]

    async def go():
        requests = [Request(app, "PUT", f"{BUNDLE}/files/a.bin") for _ in contents]
        for start in range(0, 4 * MB, MB):
            for request, content in zip(requests, contents):
                request.give(content[start : start + MB])
                await _until(request.body.empty)
        for request in requests:
            request.give(b"", more=False)
        assert [(await r.answer()).status for r in requests] == [200, 200]

    asyncio.run(go())
    assert client.get(FILE).content in contents
    assert _stored(store) == ["shared/doc/files/a.bin"]


@pytest.mark.parametrize("end", ["stored", "cut off", "too large", "stalled"])
def test_the_ninth_upload_waits_for_a_place(app, client, store, monkeypatch, end):
    async def go():
        first = [Request(app, "PUT", f"{BUNDLE}/files/{n}") for n in range(8)]
        for request in first:
            request.give(bytes(2 * MB))
        for request in first:
            await _until(lambda: request.body.empty() and request.asked.is_set())
        ninth = Request(app, "PUT", f"{BUNDLE}/files/a.bin")
        ninth.give(DATA, more=False)
        # A read is not held up.
        assert (await Request(app, "GET", "/api/docs/doc/files/none").answer()).status == 404
        await asyncio.sleep(0.1)
        assert not ninth.asked.is_set()
        if end == "stored":
            first[3].give(b"", more=False)
        elif end == "cut off":
            first[3].leave()
        elif end == "too large":
            first[3].give(bytes(7 * MB), more=False)
        else:
            monkeypatch.setattr(body_module, "STALLED_AFTER_S", 0.05)
            first[3].give(b"x")  # the wait that begins after this is the short one
        assert (await ninth.answer()).status == 200
        assert (await first[3].answer()).status == {"stored": 200, "cut off": 400, "too large": 413, "stalled": 408}[
            end
        ]
        monkeypatch.undo()
        for request in first:
            if not request.task.done():
                request.leave()
                await request.answer()

    asyncio.run(go())
    assert client.get(FILE).content == DATA
    assert _stored(store) == sorted(["shared/doc/files/a.bin", *(["shared/doc/files/3"] if end == "stored" else [])])


@pytest.mark.parametrize("size", [0, 2 * MB], ids=str)
def test_a_client_that_stalls_is_told_so(app, store, monkeypatch, size):
    monkeypatch.setattr(body_module, "STALLED_AFTER_S", 0.05)

    async def go():
        request = Request(app, "PUT", f"{BUNDLE}/files/a.bin")
        request.give(bytes(size))
        return await request.answer()

    answer = asyncio.run(go())
    assert answer.status == 408
    assert b"no data" in answer.content
    assert answer.headers[b"connection"] == b"close"
    assert _stored(store) == []


def test_a_full_storage_is_told(client, store, monkeypatch):
    stage = store.stage_file

    def on_a_full_disk(*args, **kwargs):
        staged = stage(*args, **kwargs)

        def write(data):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(staged, "_write", write)
        return staged

    monkeypatch.setattr(store, "stage_file", on_a_full_disk)
    res = client.put(f"{BUNDLE}/files/a.bin", content=DATA)
    assert res.status_code == 507
    assert "files/a.bin" in res.json()["detail"]
    assert _stored(store) == []


def test_a_file_that_is_in_use_is_told(client, store, monkeypatch):
    from paradoc.docstore.transfer import FileBusyError

    def busy(*args, **kwargs):
        raise FileBusyError("'a.bin' can't be replaced now")

    monkeypatch.setattr(store, "put_bundle_file", busy)
    res = client.put(f"{BUNDLE}/files/a.bin", content=DATA)
    assert res.status_code == 503
    assert "a.bin" in res.json()["detail"] and "again" in res.json()["detail"]
    assert _stored(store) == []


@pytest.mark.parametrize(
    "path",
    [
        "manifest.json",
        "./manifest.json",
        "static/%2E%2E/manifest.json",
        # Other names of it where the file system ignores case, or on Windows.
        "Manifest.json",
        "MANIFEST.JSON",
        "manifest.json.",
        "manifest.json%20",
        "manifest.json::$DATA",
        "x/%2E%2E/Manifest.json",
    ],
)
def test_the_manifest_has_a_limit_of_its_own(client, store, path):
    assert client.put(f"{BUNDLE}/static/manifest.json", content=bytes(2 * MB)).status_code == 200
    path = path.replace("./", "%2E/", 1) if path.startswith("./") else path
    res = client.put(f"{BUNDLE}/{path}", content=bytes(MB + 1))
    assert res.status_code == 413
    assert "1 MB" in res.json()["detail"] and "lists the documents" in res.json()["detail"]
    assert _stored(store) == ["shared/doc/static/manifest.json"]
    assert client.put(f"{BUNDLE}/manifest.json", content=bytes(MB)).status_code == 200


# ── The setting ──────────────────────────────────────────────────────


@pytest.mark.parametrize("value, expected", [(None, 200), ("", 200), (" 1 ", 1), ("10240", 10240)])
def test_the_setting_is_told(tmp_path, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("PARADOC_MAX_UPLOAD_MB")
    else:
        monkeypatch.setenv("PARADOC_MAX_UPLOAD_MB", value)
    client = TestClient(create_app(doc_store=LocalDocStore(tmp_path)))
    assert client.get("/api/info").json()["max_upload_bytes"] == expected * MB


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "200MB", "10241", "٣", "1e3"])
def test_a_wrong_setting_stops_the_start(tmp_path, monkeypatch, value):
    typer = pytest.importorskip("typer")
    pytest.importorskip("uvicorn")
    from typer.testing import CliRunner

    from paradoc.serve.cli import serve

    monkeypatch.setenv("PARADOC_MAX_UPLOAD_MB", value)
    with pytest.raises(ValueError, match="PARADOC_MAX_UPLOAD_MB"):
        create_app(doc_store=LocalDocStore(tmp_path))
    cli = typer.Typer()
    cli.command()(serve)
    result = CliRunner().invoke(cli, [str(tmp_path)])
    assert result.exit_code == 2
    assert "PARADOC_MAX_UPLOAD_MB must be a whole number of MB from 1 to 10240" in result.output
    assert repr(value) in result.output


# ── Downloads ────────────────────────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="Windows refuses to replace a file that is open")
def test_a_file_replaced_during_a_download_is_sent_as_it_was(app, client, store):
    client.put(f"{BUNDLE}/files/a.bin", content=DATA)

    # The answer is held after its first pieces, by a client that takes no more for now.
    async def held_download():
        half, go_on, sent = asyncio.Event(), asyncio.Event(), []

        async def send(message):
            sent.append(message)
            if len(sent) == 3:
                half.set()
                await go_on.wait()

        async def receive():
            await asyncio.Event().wait()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "path": FILE,
            "raw_path": FILE.encode(),
            "query_string": b"",
            "root_path": "",
            "scheme": "http",
            "headers": [],
        }
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(half.wait(), GUARD_S)
        replacing = Request(app, "PUT", f"{BUNDLE}/files/a.bin")
        replacing.give(DATA[::-1], more=False)
        assert (await replacing.answer()).status == 200
        go_on.set()
        await asyncio.wait_for(task, GUARD_S)
        return b"".join(m.get("body", b"") for m in sent[1:])

    assert asyncio.run(held_download()) == DATA
    assert client.get(FILE).content == DATA[::-1]


@pytest.mark.parametrize("size", [100, PIECE_SIZE, PIECE_SIZE + 1, len(DATA)], ids=str)
def test_a_file_or_a_part_of_it(client, size):
    data = DATA[:size]
    client.put(f"{BUNDLE}/files/a.bin", content=data)
    whole = client.get(FILE)
    assert (whole.status_code, whole.content) == (200, data)
    assert whole.headers["content-length"] == str(size)
    assert whole.headers["content-type"] == "application/octet-stream"
    assert whole.headers["accept-ranges"] == "bytes"
    etag = whole.headers["etag"]

    def ask(value, **headers):
        return client.get(FILE, headers={"Range": value, **headers})

    for asked, (start, end) in {
        "bytes=0-9": (0, 10),
        "bytes=50-": (50, size),
        "bytes=-7": (size - 7, size),
        f"bytes=1-{size * 2}": (1, size),
        f"bytes=-{size * 2}": (0, size),
    }.items():
        res = ask(asked)
        assert (res.status_code, res.content) == (206, data[start:end]), asked
        assert res.headers["content-range"] == f"bytes {start}-{end - 1}/{size}"
        assert res.headers["content-length"] == str(end - start)
        assert res.headers["etag"] == etag
    for asked in (f"bytes={size}-", "bytes=-0"):
        res = ask(asked)
        assert (res.status_code, res.headers["content-range"]) == (416, f"bytes */{size}"), asked
    for asked in ("bytes=9-1", "bytes=-", "bytes=0-1,5-6", "lines=0-1", "bytes=a-b"):
        assert (ask(asked).status_code, ask(asked).content) == (200, data), asked

    assert ask("bytes=0-9", **{"If-Range": etag}).status_code == 206
    assert client.get(FILE, headers={"If-None-Match": etag}).status_code == 304
    client.put(f"{BUNDLE}/files/a.bin", content=data[::-1])
    res = ask("bytes=0-9", **{"If-Range": etag})
    assert (res.status_code, res.content) == (200, data[::-1])
    assert client.get(FILE, headers={"If-None-Match": etag}).status_code == 200


def _bundle_with_a_model(client, tmp_path, glb: bytes, size: int):
    db = DbManager(tmp_path / "new.sqlite")
    row = {"glb_path": "assets/3d/m.glb", "sha256": hashlib.sha256(glb).hexdigest(), "source_type": "test"}
    db.add_three_d(ThreeDData(key="m", size=size, metadata={"image_path": "assets/3d/m.png"}, **row))
    db.close()
    files = {
        "paradoc.sqlite": (tmp_path / "new.sqlite").read_bytes(),
        "assets/3d/m.glb": glb,
        "assets/3d/m.png": DATA,
        "assets/3d/m/field.bin": DATA,
        "assets/presets.json": json.dumps({"a": "x" * MB}).encode(),
        "static/sections/0.json": json.dumps({"b": "x" * MB}).encode(),
        "static/tables.json": json.dumps({"c": "x" * MB}).encode(),
        "static/images.json": json.dumps({"d": "x" * MB}).encode(),
    }
    for rel, data in files.items():
        assert client.put(f"{BUNDLE}/{rel}", content=data).status_code == 200
    return files


def test_no_route_reads_a_large_file_at_once(client, store, tmp_path, monkeypatch):
    from paradoc.docstore.transfer import StoredFile

    files = _bundle_with_a_model(client, tmp_path, DATA, len(DATA))
    read_all = StoredFile.read_all

    def small_only(self):
        assert self.left <= PIECE_SIZE
        return read_all(self)

    monkeypatch.setattr(StoredFile, "read_all", small_only)
    for route, rel in {
        "3d/m/blob": "assets/3d/m.glb",
        "3d/m/poster": "assets/3d/m.png",
        "3d/m/fea/field.bin": "assets/3d/m/field.bin",
        "presets": "assets/presets.json",
        "sections/0": "static/sections/0.json",
        "tables": "static/tables.json",
        "images": "static/images.json",
    }.items():
        res = client.get(f"/api/docs/doc/{route}")
        assert (res.status_code, res.content) == (200, files[rel]), route
        assert res.headers["content-length"] == str(len(files[rel]))


def test_a_model_or_a_part_of_it(client, tmp_path):
    _bundle_with_a_model(client, tmp_path, DATA, len(DATA))
    whole = client.get("/api/docs/doc/3d/m/blob")
    assert whole.headers["etag"] == f'"{hashlib.sha256(DATA).hexdigest()}"'
    assert whole.headers["content-type"] == "model/gltf-binary"
    part = client.get("/api/docs/doc/3d/m/blob", headers={"Range": "bytes=1000000-3000000"})
    assert (part.status_code, part.content) == (206, DATA[1_000_000:3_000_001])


def test_a_model_that_the_database_does_not_describe_yet_is_not_kept(client, tmp_path):
    _bundle_with_a_model(client, tmp_path, DATA, len(DATA) - 1)
    res = client.get("/api/docs/doc/3d/m/blob")
    assert (res.status_code, res.content) == (200, DATA)
    assert res.headers["cache-control"] == "no-store"
    assert hashlib.sha256(DATA).hexdigest() not in str(res.headers)


@pytest.mark.parametrize("size, parsed", [(8 * MB, True), (8 * MB + 1, False)])
def test_plots_in_one_large_file_are_not_taken_apart(tmp_path, size, parsed):
    static = tmp_path / "shared" / "doc" / "static"
    static.mkdir(parents=True)
    write_manifest(static.parent, doc_id="doc")
    plots = json.dumps({"p": {"figure": {}}}).encode().ljust(size)
    (static / "plots.json").write_bytes(plots)
    client = TestClient(create_app(doc_store=LocalDocStore(tmp_path)))
    for route in ("plots-index", "plots/p/figure"):
        res = client.get(f"/api/docs/doc/{route}")
        assert res.status_code == (200 if parsed else 404)
        assert parsed or "8 MB" in res.json()["detail"]
    # The reader takes the whole file when there is no index.
    assert client.get("/api/docs/doc/plots").content == plots


# ── A real server ────────────────────────────────────────────────────

SERVER = """
import socket, sys
from pathlib import Path
import uvicorn
from paradoc.docstore import LocalDocStore
from paradoc.serve.app import create_app

sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen()
app = create_app(doc_store=LocalDocStore(Path(sys.argv[1])))
config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1)
print(sock.getsockname()[1], flush=True)
uvicorn.Server(config).run(sockets=[sock])
"""


@pytest.fixture
def server(tmp_path):
    """A server in a process of its own. Its port listens before it is printed, so there is nothing to wait for."""
    pytest.importorskip("uvicorn")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARADOC_")}
    env["PYTHONPATH"] = os.pathsep.join([str(Path(paradoc.__file__).parents[1]), env.get("PYTHONPATH", "")])
    root, log = tmp_path / "store", tmp_path / "server.log"
    command = [sys.executable, "-c", SERVER, str(root)]
    with log.open("wb") as err, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=err, env=env) as proc:
        try:
            port = proc.stdout.readline()
            assert port, log.read_text()
            yield SimpleNamespace(proc=proc, port=int(port), root=root)
        finally:
            proc.kill()


def _peak(server) -> int:
    found = re.search(r"VmHWM:\s+(\d+) kB", Path(f"/proc/{server.proc.pid}/status").read_text())
    if found is None:
        pytest.skip("this system does not tell a process's peak memory")
    return int(found[1]) * 1024


@pytest.mark.skipif(sys.platform != "linux", reason="reads the server's peak memory from /proc")
def test_the_server_does_not_grow_with_a_file(server):
    def request(method, path, body=None, size=0):
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=60)
        try:
            conn.request(method, path, body=body, headers={"Content-Length": str(size)} if body else {})
            res = conn.getresponse()
            digest, length = hashlib.sha256(), 0
            while piece := res.read(MB):
                digest.update(piece)
                length += len(piece)
            return res.status, length, digest.hexdigest()
        finally:
            conn.close()

    path = server.root / "shared" / "doc" / "files" / "a.bin"
    # What the server loads for its first transfers is no part of the comparison.
    for size in (3 * MB, 100 * MB):
        before = _peak(server)
        sent = hashlib.sha256()

        def pieces():
            for number in range(size // MB):
                piece = bytes([number]) * MB
                sent.update(piece)
                yield piece

        assert request("PUT", f"{BUNDLE}/files/a.bin", pieces(), size)[0] == 200
        assert request("GET", FILE) == (200, size, sent.hexdigest())
    path.unlink()
    assert _peak(server) - before < 30 * MB


@pytest.mark.skipif(os.name == "nt", reason="Windows has no signal that asks a process to stop")
def test_a_server_that_stops_removes_the_uploads_under_way(server):
    with socket.create_connection(("127.0.0.1", server.port), timeout=GUARD_S) as conn:
        head = f"PUT {BUNDLE}/files/a.bin HTTP/1.1\r\nHost: test\r\nContent-Length: {10 * MB}\r\n\r\n"
        conn.sendall(head.encode() + bytes(3 * MB))
        deadline = time.monotonic() + GUARD_S
        while not list(server.root.glob(".uploads/*.part")):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        server.proc.send_signal(signal.SIGTERM)
        server.proc.wait(GUARD_S)
    assert list(server.root.rglob("*")) == []


def test_the_page_is_read_whole_once_a_version(tmp_path, monkeypatch):
    from paradoc.docstore.transfer import StoredFile

    site = tmp_path / "site"
    site.mkdir()
    client = TestClient(create_app(doc_store=LocalDocStore(tmp_path / "store"), static_dir=site))
    whole = []
    read_all = StoredFile.read_all
    monkeypatch.setattr(StoredFile, "read_all", lambda self: whole.append(self.size) or read_all(self))
    policies = set()
    for number in (1, 2):
        page = f"<script>f({number})</script>".encode().ljust(MB + number)
        (site / "index.html").write_bytes(page)
        for path in ("/", "/any/address", "/index.html"):
            res = client.get(path)
            assert (res.status_code, res.content) == (200, page)
            assert res.headers["content-type"] == "text/html; charset=utf-8"
            policies.add(res.headers["content-security-policy"])
    assert whole == [MB + 1, MB + 2]
    assert len(policies) == 2
