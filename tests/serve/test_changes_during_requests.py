"""What a request gets for a document that is deleted or damaged meanwhile, from both stores."""

import hashlib
import logging
import pathlib

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import DbManager, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore, write_manifest  # noqa: E402
from paradoc.serve import create_app  # noqa: E402

DOC = "doc"
GLB = b"glb" * 100
FILES = {
    "files/a.txt": b"file",
    "static/manifest.json": b'{"static": 1}',
    "static/sections/0.json": b'{"section": 0}',
    "static/plots.json": b'{"p": {}}',
    "static/tables.json": b'{"t": {}}',
    "static/images.json": b'{"i": ""}',
    "assets/presets.json": b'{"front": {}}',
    "assets/3d/m1.glb": GLB,
    "assets/3d/m1.png": b"poster",
    "assets/3d/m1/mesh.bin": b"mesh",
}
# The answer for a missing file, by route. The bulk routes answer with an empty object, as for a
# document that never had such a file.
ROUTES = {
    "manifest": 404,
    "sections/0": 404,
    "files/a.txt": 404,
    "3d/m1/poster": 404,
    "3d/m1/fea/mesh.bin": 404,
    "3d/m1/blob": 404,
    "plots": {},
    "tables": {},
    "images": {},
    "presets": {},
    "plots-index": None,
}


def _write(bundle, doc_id=DOC):
    bundle.mkdir(parents=True)
    write_manifest(bundle, doc_id=doc_id)
    for rel, data in FILES.items():
        (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
        (bundle / rel).write_bytes(data)
    db = DbManager(bundle / "paradoc.sqlite")
    db.add_three_d(
        ThreeDData(
            key="m1",
            glb_path="assets/3d/m1.glb",
            format="glb",
            camera_pos="iso_3",
            caption="",
            sha256=hashlib.sha256(GLB).hexdigest(),
            size=len(GLB),
            source_type="cad_model_file",
            metadata={"image_path": "assets/3d/m1.png"},
        )
    )
    db.close()


def _manifest(tmp_path, doc_id) -> bytes:
    write_manifest(tmp_path / "manifest", doc_id=doc_id)
    return (tmp_path / "manifest" / "manifest.json").read_bytes()


class _Without:
    """An object store in which some methods are replaced."""

    def __init__(self, store, **methods):
        self._wrapped = store
        self.__dict__.update(methods)

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


class Folder:
    """Documents in a folder. `delete_before_reads`: each file is gone when it is opened."""

    def __init__(self, tmp_path, monkeypatch):
        self.shared = tmp_path / "root" / "shared"
        self.shared.mkdir(parents=True)
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.store = LocalDocStore(tmp_path / "root")

    def add(self, doc_id=DOC):
        _write(self.shared / doc_id, doc_id)

    def add_manifest(self, doc_id):
        self.put(f"{doc_id}/manifest.json", _manifest(self.tmp_path, doc_id))

    def put(self, rel, data):
        path = self.shared / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def delete_before_reads(self):
        for name in ("open", "read_bytes"):  # Python 3.14 reads without `Path.open`
            original = getattr(pathlib.Path, name)

            def gone(path, *args, _original=original, **kwargs):
                if self.shared in path.parents:
                    path.unlink(missing_ok=True)
                return _original(path, *args, **kwargs)

            self.monkeypatch.setattr(pathlib.Path, name, gone)


class Objects:
    """Documents in an object store."""

    def __init__(self, tmp_path, monkeypatch):
        self.obstore = pytest.importorskip("obstore")
        from obstore.store import MemoryStore

        from paradoc.docstore.s3 import S3DocStore

        self.tmp_path = tmp_path
        self.memory = MemoryStore()
        self.store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=tmp_path / "cache")
        self.store._store = self.memory

    def add(self, doc_id=DOC):
        source = self.tmp_path / "source" / doc_id
        _write(source, doc_id)
        for path in source.rglob("*"):
            if path.is_file():
                self.put(f"{doc_id}/{path.relative_to(source).as_posix()}", path.read_bytes())

    def add_manifest(self, doc_id):
        self.put(f"{doc_id}/manifest.json", _manifest(self.tmp_path, doc_id))

    def put(self, rel, data):
        self.obstore.put(self.memory, f"shared/{rel}", data)

    def delete_before_reads(self):
        memory = self.memory

        def get(key):
            if not key.endswith(".sqlite"):
                memory.delete(key)
            return memory.get(key)

        def get_range(key, **kwargs):
            memory.delete(key)
            return memory.get_range(key, **kwargs)

        self.store._store = _Without(memory, get=get, get_range=get_range)


@pytest.fixture(params=[Folder, Objects], ids=["folder", "objects"])
def storage(request, tmp_path, monkeypatch):
    return request.param(tmp_path, monkeypatch)


def _client(storage, **kwargs):
    return TestClient(create_app(doc_store=storage.store), **kwargs)


@pytest.mark.parametrize("route", ROUTES)
def test_a_file_deleted_between_the_check_and_the_read_is_missing(storage, route):
    storage.add()
    client = _client(storage)
    url = f"/api/scopes/shared/docs/{DOC}/{route}"
    assert client.get(url).status_code == 200
    storage.delete_before_reads()

    response = client.get(url)
    if ROUTES[route] == 404:
        assert response.status_code == 404
    else:
        assert response.status_code == 200
        if ROUTES[route] is not None:
            assert response.json() == ROUTES[route]


# ---------------- manifests that can't be read ----------------

UNREADABLE = {
    "empty": b"",
    "cut": b'{"doc_id": "bad", "paradoc',
    "list": b"[]",
    "other-form": b'{"docId": "bad"}',
    "not-utf-8": b"\xff\xfe\x00",
}


def _listed(client) -> list[list[str]]:
    """The shared documents that each listing route gives."""
    docs = client.get("/api/docs").json()
    landing = client.get("/api/landing").json()
    return [
        docs["docs"],
        docs["groups"][0]["docs"],
        client.get("/api/scopes/shared/docs").json()["docs"],
        [d["id"] for d in landing["shared"]],
        [d["id"] for d in client.get("/api/library").json()["docs"]],
        [d["id"] for d in client.get("/api/library?sizes=1").json()["docs"]],
    ]


@pytest.mark.parametrize("content", UNREADABLE.values(), ids=UNREADABLE)
def test_a_document_with_an_unreadable_manifest_is_left_out_of_every_listing(storage, content, caplog):
    for doc_id in ("a", "bad", "z"):
        storage.add(doc_id)
    client = _client(storage)
    assert _listed(client) == [["a", "bad", "z"]] * 6
    good = client.get("/api/library").json()["docs"]
    assert all(d["published_at"] for d in good)

    def warnings():
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]

    storage.put("bad/manifest.json", content)
    assert _listed(client) == [["a", "z"]] * 6
    assert client.get("/api/library").json()["docs"] == [d for d in good if d["id"] != "bad"]
    (warning,) = warnings()  # one for all these requests
    assert "'bad'" in warning and "manifest.json" in warning

    storage.add_manifest("bad")
    assert _listed(client) == [["a", "bad", "z"]] * 6
    assert len(warnings()) == 1
    storage.put("bad/manifest.json", content)
    assert _listed(client) == [["a", "z"]] * 6
    assert len(warnings()) == 2


def test_an_object_store_lists_what_it_finds_no_manifest_for(tmp_path, monkeypatch):
    """A document without a manifest, and one whose manifest can't be fetched now, keep their places."""
    objects = Objects(tmp_path, monkeypatch)
    objects.put("plain/static/manifest.json", b"{}")
    objects.add("a")
    assert objects.store.list_doc_ids() == ["a", "plain"]

    def fail(key):
        raise ConnectionError("storage cannot be reached")

    monkeypatch.setattr(objects.store, "_store", _Without(objects.memory, get=fail))
    monkeypatch.setattr(objects.store, "_list_stored_ids", lambda scope: ["a", "plain"])
    assert objects.store.list_doc_ids() == ["a", "plain"]


def test_a_library_request_fetches_each_manifest_once(tmp_path, monkeypatch):
    objects = Objects(tmp_path, monkeypatch)
    doc_ids = [f"d{i}" for i in range(5)]
    for doc_id in doc_ids:
        objects.add(doc_id)
    fetched = []
    fetch = objects.store._fetch_object
    monkeypatch.setattr(objects.store, "_fetch_object", lambda key: fetched.append(key) or fetch(key))
    docs = _client(objects).get("/api/library").json()["docs"]
    assert [d["id"] for d in docs] == doc_ids
    assert sorted(fetched) == [f"shared/{d}/manifest.json" for d in doc_ids]


# ---------------- paths that lead outside ----------------

READ_ROUTES = [*ROUTES, "manifest/files", "3d/m1/meta", "tables/t1", "plots/p1", "plots/p1/figure"]


@pytest.mark.parametrize("prefix", ["/api/docs", "/api/scopes/shared/docs"])
@pytest.mark.parametrize("route", READ_ROUTES)
def test_no_route_reads_a_document_that_is_a_link_to_the_outside(tmp_path, monkeypatch, caplog, prefix, route):
    folder = Folder(tmp_path, monkeypatch)
    _write(tmp_path / "secret", "linked")
    try:
        (folder.shared / "linked").symlink_to(tmp_path / "secret", target_is_directory=True)
    except OSError:
        pytest.skip("links can't be created here")
    with caplog.at_level(logging.WARNING, logger="paradoc"):
        response = _client(folder, raise_server_exceptions=False).get(f"{prefix}/linked/{route}")
    empty = {"doc_id": "linked", "files": []}
    assert response.status_code in (404, 500) or response.json() == empty
    # The server's log says where it leads, the answer does not.
    assert "secret" in caplog.text
    assert "secret" not in response.text


@pytest.mark.parametrize("path", ["../../../../secret/files/a.txt", "/secret/files/a.txt"])
@pytest.mark.parametrize("route", ["files/{}", "3d/m1/fea/{}"])
def test_a_path_in_a_request_does_not_lead_outside(tmp_path, monkeypatch, path, route):
    folder = Folder(tmp_path, monkeypatch)
    folder.add()
    _write(tmp_path / "secret")
    if path.startswith("/"):
        path = str(tmp_path) + path
    quoted = path.replace("..", "%2e%2e").replace("/", "%2F").replace("\\", "%5C")
    client = _client(folder)
    assert client.get(f"/api/docs/{DOC}/{route.format(quoted)}").status_code == 404
    assert client.put(f"/api/scopes/shared/docs/{DOC}/bundle/{quoted}", content=b"x").status_code == 400
    assert (tmp_path / "secret" / "files" / "a.txt").read_bytes() == b"file"
