"""Storage reads of async routes run in worker threads, and a 3D asset is opened before its answer starts.

A blocked read is an event that the test sets, never a sleep. ``GUARD_S`` only ends a run in which the
event loop itself is blocked, so that such a run fails instead of hanging.
"""

import asyncio
import hashlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import DbManager, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.serve import create_app  # noqa: E402

GUARD_S = 20
GLB = bytes(range(256)) * 8192  # 2 MiB: more than one chunk
BLOB = "/api/docs/doc/3d/fig/blob"


class Gate:
    """A point where a storage call waits until the test lets it go on."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.gave_up = False

    def wait(self):
        self.entered.set()
        if not self.release.wait(GUARD_S):
            self.gave_up = True


def _write_bundle(bundle: Path) -> Path:
    (bundle / "assets" / "3d").mkdir(parents=True)
    write_manifest(bundle, doc_id="doc")
    (bundle / "assets" / "3d" / "fig.glb").write_bytes(GLB)
    db = DbManager(bundle / "paradoc.sqlite")
    db.add_three_d(
        ThreeDData(
            key="fig",
            glb_path="assets/3d/fig.glb",
            format="glb",
            camera_pos="iso_3",
            caption="",
            sha256=hashlib.sha256(GLB).hexdigest(),
            size=len(GLB),
            source_type="cad_model_file",
        )
    )
    db.close()
    return bundle


@pytest.fixture
def bundle(tmp_path):
    return _write_bundle(tmp_path / "bundle")


@pytest.fixture
def s3_store(tmp_path, bundle):
    obstore = pytest.importorskip("obstore")
    from obstore.store import MemoryStore

    from paradoc.docstore.s3 import S3DocStore

    store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=tmp_path / "cache")
    store._store = MemoryStore()
    for p in bundle.rglob("*"):
        if p.is_file():
            obstore.put(store._store, f"shared/doc/{p.relative_to(bundle).as_posix()}", p.read_bytes())
    return store


class SlowObjects:
    """An object store whose objects are read from only after a wait at a gate."""

    def __init__(self, inner, gate):
        self._inner, self._gate = inner, gate

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def get(self, key):
        got = self._inner.get(key)

        def stream(**kwargs):
            if key.endswith(".glb"):
                self._gate.wait()
            return got.stream(**kwargs)

        return SimpleNamespace(meta=got.meta, stream=stream)


class WatchedFile:
    """A real file that counts its reads and may wait at a gate before each."""

    def __init__(self, fh, gate=None):
        self._fh, self._gate = fh, gate
        self.reads = 0

    def read(self, n=-1):
        self.reads += 1
        if self._gate is not None:
            self._gate.wait()
        return self._fh.read(n)

    def fileno(self):
        return self._fh.fileno()

    def close(self):
        self._fh.close()

    @property
    def closed(self):
        return self._fh.closed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _watch_glb(monkeypatch, gate=None):
    opened = []
    real_open = Path.open

    def _open(self, *args, **kwargs):
        fh = real_open(self, *args, **kwargs)
        if self.name != "fig.glb":
            return fh
        opened.append(WatchedFile(fh, gate))
        return opened[-1]

    monkeypatch.setattr(Path, "open", _open)
    return opened


async def _health_during(app, url, gate):
    """Ask for ``url``, and for /api/health while the storage call behind ``url`` waits at ``gate``."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        slow = asyncio.create_task(client.get(url))
        assert await asyncio.to_thread(gate.entered.wait, GUARD_S)
        health = await client.get("/api/health")
        blocked_meanwhile = not gate.gave_up and not slow.done()
        gate.release.set()
        return health, blocked_meanwhile, await slow


def _check_not_blocked(app, url, gate, content):
    health, blocked_meanwhile, res = asyncio.run(_health_during(app, url, gate))
    assert health.status_code == 200
    assert blocked_meanwhile, "the health request was answered only after the storage read ended"
    assert res.status_code == 200
    assert res.content == content


def test_blob_metadata_read_does_not_block_other_requests(bundle):
    gate = Gate()

    class Store(LocalDocStore):
        def get_three_d_meta(self, *args, **kwargs):
            gate.wait()
            return super().get_three_d_meta(*args, **kwargs)

    _check_not_blocked(create_app(doc_store=Store(bundle)), BLOB, gate, GLB)


def test_blob_file_read_does_not_block_other_requests(bundle, monkeypatch):
    gate = Gate()
    _watch_glb(monkeypatch, gate)
    _check_not_blocked(create_app(doc_store=LocalDocStore(bundle)), BLOB, gate, GLB)


def test_blob_object_read_does_not_block_other_requests(s3_store):
    gate = Gate()
    s3_store._store = SlowObjects(s3_store._store, gate)
    _check_not_blocked(create_app(doc_store=s3_store), BLOB, gate, GLB)


def test_frontend_file_read_does_not_block_other_requests(bundle, tmp_path, monkeypatch):
    gate = Gate()
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_bytes(b"<html></html>")
    real_open = Path.open

    def _open(self, *args, **kwargs):
        if self.name == "index.html":
            gate.wait()
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _open)
    app = create_app(doc_store=LocalDocStore(bundle), static_dir=static)
    _check_not_blocked(app, "/some/page", gate, b"<html></html>")


def test_blob_with_a_missing_file_is_404(bundle):
    (bundle / "assets" / "3d" / "fig.glb").unlink()
    assert TestClient(create_app(doc_store=LocalDocStore(bundle))).get(BLOB).status_code == 404


def test_blob_with_a_missing_object_is_404(s3_store):
    s3_store._store.delete("shared/doc/assets/3d/fig.glb")
    client = TestClient(create_app(doc_store=s3_store))
    assert client.get(BLOB).status_code == 404
    assert client.get("/api/docs/unknown/3d/fig/blob").status_code == 404


def test_blob_file_is_closed_after_a_full_download(bundle, monkeypatch):
    opened = _watch_glb(monkeypatch)
    assert TestClient(create_app(doc_store=LocalDocStore(bundle))).get(BLOB).content == GLB
    assert [fh.closed for fh in opened] == [True]


@pytest.mark.parametrize("while_reading", [False, True], ids=["while-sending", "while-reading"])
def test_a_client_that_leaves_ends_the_reading_and_closes_the_file(bundle, monkeypatch, while_reading):
    gate = Gate() if while_reading else None
    opened = _watch_glb(monkeypatch, gate)
    app = create_app(doc_store=LocalDocStore(bundle))
    asgi_scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": BLOB,
        "raw_path": BLOB.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("test", 1),
        "server": ("test", 80),
        "state": {},
    }

    async def go():
        leave = asyncio.Event()

        async def receive():
            if while_reading:
                await asyncio.to_thread(gate.entered.wait, GUARD_S)
            else:
                await leave.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                leave.set()
                await asyncio.Event().wait()  # a connection that takes no more data

        request = asyncio.create_task(app(asgi_scope, receive, send))
        if while_reading:
            assert await asyncio.to_thread(gate.entered.wait, GUARD_S)
            # The read under way ends only now, after the client left.
            await asyncio.wait([request], timeout=0.2)
            gate.release.set()
        await request
        return [(fh.closed, fh.reads) for fh in opened]

    assert asyncio.run(go()) == [(True, 1)]
