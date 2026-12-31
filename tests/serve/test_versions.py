"""A publish goes live in one step: its files are uploaded as a version of their own, and one request switches to it.

Both stores, and two server processes on one storage: two store objects, each with locks of its own.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import (
    TimeoutError as StillRunning,  # its own class in Python 3.10
)
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from paradoc.db import DbManager, PlotData, TableData, ThreeDData  # noqa: E402
from paradoc.docstore import LocalDocStore, base, versioned  # noqa: E402
from paradoc.docstore.scope import Scope  # noqa: E402
from paradoc.serve import auth as auth_module  # noqa: E402
from paradoc.serve import db as db_module  # noqa: E402
from paradoc.serve.app import create_app  # noqa: E402

HOUR = 3600.0
WAIT = 20
PROJECT = "aaaaaaaa-0000-4000-8000-000000000001"
VERSION = "X-Paradoc-Version"
CLAIM = ".upload-claim.json"
USERS = {
    f"paradoc_{name}": auth_module.User(
        id=f"11111111-0000-4000-8000-{number:012d}",
        iss="test",
        subject=name,
        email=f"{name}@example.com",
        display_name=name,
        groups=frozenset(),
        is_admin=name == "admin",
    )
    for number, name in enumerate(("one", "two", "admin"), 1)
}


# ---------------- two servers on one storage ----------------


class Folder:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path / "root"
        self.root.mkdir()

    def store(self, name):
        return LocalDocStore(self.root)

    def files(self) -> dict[str, bytes]:
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def place(self, rel, data):
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_bytes(data)


class Objects:
    def __init__(self, tmp_path, monkeypatch):
        obstore = pytest.importorskip("obstore")
        self.memory = pytest.importorskip("obstore.store").MemoryStore()
        self.tmp_path = tmp_path
        # The in-memory store stops for ever when an object is overwritten in one thread during a listing in another:
        # one waits for the store's lock and has Python's, the other the reverse. So it gets one request at a time.
        one_at_a_time = threading.Lock()

        def guarded(function):
            def call(*args, **kwargs):
                with one_at_a_time:
                    found = function(*args, **kwargs)
                    return list(found) if function.__name__ == "list" else found

            return call

        for name in ("put", "get", "head", "delete", "list", "list_with_delimiter"):
            monkeypatch.setattr(obstore, name, guarded(getattr(obstore, name)))

    def store(self, name):
        from paradoc.docstore.s3 import S3DocStore

        cache = self.tmp_path / f"cache-{name}"
        store = S3DocStore(bucket="b", endpoint="http://localhost:1", region="r", cache_dir=cache)
        store._store = self.memory
        return store

    def files(self) -> dict[str, bytes]:
        import obstore

        keys = [entry["path"] for batch in obstore.list(self.memory) for entry in batch]
        return {key: bytes(self.memory.get(key).bytes()) for key in keys}

    def place(self, rel, data):
        self.memory.put(rel, data)


@pytest.fixture(params=[Folder, Objects], ids=["folder", "objects"])
def storage(request, tmp_path, monkeypatch):
    return request.param(tmp_path, monkeypatch)


@pytest.fixture
def servers(storage, monkeypatch):
    """Two apps with sign-in; API tokens are looked up in USERS."""
    provider = {"name": "test", "issuer": "https://issuer.invalid", "client_id": "test"}
    monkeypatch.setenv("PARADOC_AUTH_ENABLED", "true")
    monkeypatch.setenv("PARADOC_OIDC_PROVIDERS_JSON", json.dumps([provider]))

    async def resolve(request, token):
        return USERS.get(token)

    async def is_member(pool, *, project_id, user_id):
        return project_id == PROJECT

    monkeypatch.setattr(auth_module, "_resolve_api_token", resolve)

    async def no_projects(pool, user_id):
        return []

    monkeypatch.setattr(db_module, "is_project_member", is_member)
    monkeypatch.setattr(db_module, "list_user_projects", no_projects)
    out = []
    for name in ("a", "b"):
        store = storage.store(name)
        app = create_app(doc_store=store)
        app.state.db_pool = object()
        out.append(SimpleNamespace(store=store, app=app))
    return out


@pytest.fixture
def clock(monkeypatch):
    """The server's time; files keep the time of the system."""
    clock = SimpleNamespace(ahead=0.0)
    now = time.time
    for module in (base, versioned):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now() + clock.ahead))
    return clock


class Client:
    def __init__(self, server, name="admin", scope="shared", doc="doc"):
        self.http = TestClient(server.app, headers={"Authorization": f"Bearer paradoc_{name}"})
        self.url = f"/api/scopes/{scope}/docs/{doc}"

    def put(self, rel, data=b"{}", upload=None):
        query = "" if upload is None else f"?upload={upload}"
        return self.http.put(f"{self.url}/bundle/{rel}{query}", content=data)

    def go_live(self, upload, files):
        sizes = {rel: len(data) for rel, data in files.items()}
        return self.http.post(f"{self.url}/publish", json={"upload": upload, "files": sizes})

    def upload(self, files, upload=None) -> str:
        upload = upload or uuid.uuid4().hex
        for rel, data in files.items():
            res = self.put(rel, data, upload)
            assert (res.status_code, res.json().get("upload")) == (200, upload), res.text
        return upload

    def publish(self, files) -> str:
        upload = self.upload(files)
        res = self.go_live(upload, files)
        assert (res.status_code, res.json().get("version")) == (200, upload), res.text
        return upload

    def publish_file_by_file(self, files):
        for rel, data in files.items():
            assert self.put(rel, data).status_code == 200

    def get(self, route, version=None):
        return self.http.get(f"{self.url}/{route}" + ("" if version is None else f"?version={version}"))

    def delete(self):
        return self.http.delete(self.url)


# ---------------- a bundle in which every file names its number ----------------

ROUTES = {
    "manifest": lambda res: res.json()["n"],
    "sections/0": lambda res: res.json()["n"],
    "plots": lambda res: res.json()["p"]["caption"],
    "plots-index": lambda res: res.json()["p"]["caption"],
    "plots/p/figure": lambda res: res.json()["caption"],
    "plots/p": lambda res: res.json()["caption"],
    "tables": lambda res: res.json()["n"],
    "tables/t": lambda res: res.json()["caption"],
    "images": lambda res: res.json()["n"],
    "presets": lambda res: res.json()["n"],
    "files/a.txt": lambda res: res.text,
    "3d/m/meta": lambda res: res.json()["caption"],
    "3d/m/poster": lambda res: res.text,
    "3d/m/fea/mesh.bin": lambda res: res.text,
    "3d/m/blob": lambda res: res.content[:1].decode(),
    "manifest/files": lambda res: next(f["rel_path"][-1] for f in res.json()["files"] if "only-in" in f["rel_path"]),
}


@pytest.fixture(scope="session")
def bundles(tmp_path_factory):
    folder = tmp_path_factory.mktemp("bundles")

    def make(n: str, image_path="assets/3d/m.png", glb_path="assets/3d/m.glb") -> dict[str, bytes]:
        glb = n.encode() * 500
        path = folder / f"{uuid.uuid4().hex}.sqlite"
        db = DbManager(path)
        db.add_plot(PlotData(key="p", plot_type="custom", data={}, caption=n))
        db.add_table(TableData(key="t", columns=[], cells=[], caption=n))
        db.add_three_d(
            ThreeDData(
                key="m",
                glb_path=glb_path,
                caption=n,
                sha256=hashlib.sha256(glb).hexdigest(),
                size=len(glb),
                source_type="test",
                metadata={"image_path": image_path},
            )
        )
        db.close()
        text, number = n.encode(), json.dumps({"n": n}).encode()
        return {
            "manifest.json": json.dumps({"paradoc_version": "0", "doc_id": "doc", "published_at": n}).encode(),
            "assets/3d/m.glb": glb,
            "paradoc.sqlite": path.read_bytes(),
            "static/manifest.json": number,
            "static/sections/0.json": number,
            "static/plots.json": json.dumps({"p": {"caption": n}}).encode(),
            "static/tables.json": number,
            "static/images.json": number,
            "assets/presets.json": number,
            "files/a.txt": text,
            f"files/only-in-{n}": text,
            "assets/3d/m.png": text,
            "assets/3d/m/mesh.bin": text,
        }

    return SimpleNamespace(make=make, all={n: make(n) for n in "123"})


def _seen(client, version=None, routes=ROUTES) -> set:
    """What the routes answer: the numbers of the bundles, or the status of an error."""
    answers = {route: client.get(route, version) for route in routes}
    blob = answers.get("3d/m/blob")
    if blob is not None and blob.status_code == 200:
        assert hashlib.sha256(blob.content).hexdigest() == blob.headers["X-Paradoc-Sha256"]
    return {ROUTES[r](res) if res.status_code == 200 else res.status_code for r, res in answers.items()}


# ---------------- one version for a reader ----------------


@pytest.mark.parametrize("scope", ["shared", "user:me", f"project:{PROJECT}"])
def test_a_publish_is_live_after_its_last_request_and_not_before(servers, bundles, scope):
    client = Client(servers[0], scope=scope)
    first = client.publish(bundles.all["1"])
    upload = uuid.uuid4().hex
    for rel, data in bundles.all["2"].items():
        assert client.put(rel, data, upload).status_code == 200
        assert _seen(client, routes=["manifest", "files/a.txt", "3d/m/blob"]) == {"1"}
    assert _seen(client) == {"1"}
    assert client.go_live(upload, bundles.all["2"]).status_code == 200
    assert _seen(client) == {"2"}
    assert client.get("manifest").headers[VERSION] == upload
    assert client.get("manifest", first).headers[VERSION] == first
    # A page from another origin can read it, too.
    assert client.get("manifest").headers["Access-Control-Expose-Headers"] == VERSION
    assert _seen(client, first) == {"1"}


def test_the_short_addresses_take_a_version_too(servers, bundles):
    client = Client(servers[0])
    first = client.publish(bundles.all["1"])
    client.publish(bundles.all["2"])
    client.url = "/api/docs/doc"
    assert _seen(client, first) == {"1"} and _seen(client) == {"2"}
    assert _seen(client, "0" * 32) == {410}


def test_readers_that_follow_a_version_get_no_other_during_publishes(servers, bundles):
    writer, stop = Client(servers[0]), threading.Event()
    writer.publish(bundles.all["1"])

    def read(server):
        client, answers = Client(server, "two"), []
        while not stop.is_set() or not answers:
            opened = client.get("manifest")
            answers.append({opened.json()["n"]} | _seen(client, opened.headers[VERSION]))
        return answers

    with ThreadPoolExecutor(2) as pool:
        readers = [pool.submit(read, server) for server in servers]
        try:
            for n in "231231":
                writer.publish(bundles.all[n])
        finally:
            stop.set()
        answers = [seen for reader in readers for seen in reader.result(WAIT)]
    assert [seen for seen in answers if len(seen) != 1] == []


def test_a_file_that_is_dropped_is_not_served(servers, bundles):
    client = Client(servers[0])
    client.publish_file_by_file({**bundles.all["1"], "static/sections/1.json": b"{}"})
    client.publish({**bundles.all["2"], "static/sections/1.json": b"{}"})
    dropped = ("static/sections/1.json", "static/plots.json", "static/tables.json")
    client.publish({rel: data for rel, data in bundles.all["3"].items() if rel not in dropped})
    assert client.get("sections/1").status_code == 404
    assert client.get("files/only-in-1").status_code == 404 and client.get("files/only-in-2").status_code == 404
    assert client.get("plots/p/figure").status_code == 404
    assert [client.get(route).json() for route in ("plots", "tables", "plots-index")] == [{}, {}, {}]


def test_two_versions_read_in_turn_have_a_database_each(servers, bundles, monkeypatch):
    """Neither the connections, the local copies nor the parsed plots of one version are taken for the other's."""
    client, store, read = Client(servers[0]), servers[0].store, []
    for name in ("_fetch_copy", "open_static_file"):
        original = getattr(store, name, None)
        if original is not None:
            monkeypatch.setattr(store, name, lambda *a, _f=original, _n=name, **k: read.append((_n, *a)) or _f(*a, **k))
    first, second = client.publish(bundles.all["1"]), client.publish(bundles.all["2"])
    for _ in range(3):
        assert _seen(client, first) == {"1"}
        assert _seen(client, second) == {"2"}
    assert len([call for call in read if call[0] == "_fetch_copy"]) == (0 if isinstance(store, LocalDocStore) else 2)
    # Once for each version by the address for all plots in every round, and once to take the file apart.
    assert len([call for call in read if call[-1] == "plots.json"]) == 2 * 3 + 2
    Client(servers[1]).delete()
    assert _seen(client, first) == _seen(client, second) == {410}
    assert _seen(client, routes=["manifest", "tables/t", "3d/m/blob", "files/a.txt"]) == {404}


# ---------------- a publish that does not get to its end ----------------


def test_a_publish_cut_off_after_any_file_leaves_the_old_version(servers, storage, bundles):
    client = Client(servers[0])
    live = client.publish(bundles.all["1"])
    new = bundles.all["2"]
    for sent in range(len(new)):
        upload = client.upload(dict(list(new.items())[:sent]))
        res = client.go_live(upload, new)
        assert res.status_code == 409 and list(new)[sent] in res.json()["detail"]
        assert client.get("manifest").headers[VERSION] == live
    assert _seen(client) == {"1"}


def test_a_short_file_stops_the_switch_and_is_named(servers, bundles):
    client = Client(servers[0])
    client.publish(bundles.all["1"])
    upload = client.upload({**bundles.all["2"], "files/a.txt": b"longer"})
    res = client.go_live(upload, bundles.all["2"])
    assert res.status_code == 409 and "files/a.txt (6 of 1 bytes)" in res.json()["detail"]
    assert _seen(client) == {"1"}
    # The file is sent again, and the same request goes through; also twice.
    client.upload({"files/a.txt": b"2"}, upload)
    for _ in range(2):
        assert client.go_live(upload, bundles.all["2"]).status_code == 200
    assert _seen(client) == {"2"}


def test_a_long_list_of_missing_files_is_cut(servers, bundles):
    client = Client(servers[0])
    upload = client.upload(bundles.all["1"])
    detail = client.go_live(upload, {**bundles.all["1"], **{f"files/{i}": b"" for i in range(50)}}).json()["detail"]
    assert detail.count("missing") == 20 and detail.endswith("and 30 more")


@pytest.mark.parametrize("manifest", [b"", b"[]", b"{}", b'{"doc_id": "doc"}', b"[" * 100_000], ids=range(5))
def test_a_version_without_a_readable_manifest_is_not_made_live(servers, bundles, manifest):
    client = Client(servers[0])
    client.publish(bundles.all["1"])
    broken = {**bundles.all["2"], "manifest.json": manifest}
    res = client.go_live(client.upload(broken), broken)
    assert res.status_code == 409 and "manifest.json" in res.json()["detail"]
    assert _seen(client) == {"1"}


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"{}",
        b'{"upload": "%s"}' % (b"0" * 32),
        b'{"upload": "%s", "files": ["manifest.json"]}' % (b"0" * 32),
        b'{"upload": "%s", "files": {"a": 1}}' % (b"0" * 32),
        b'{"upload": "%s", "files": {"manifest.json": "1"}}' % (b"0" * 32),
        b'{"upload": "../doc", "files": {"manifest.json": 1}}',
        b'{"upload": 1, "files": {"manifest.json": 1}}',
    ],
)
def test_a_malformed_publish_request_is_refused(servers, storage, body):
    client = Client(servers[0])
    assert client.http.post(f"{client.url}/publish", content=body).status_code == 400
    assert storage.files() == {}


def test_two_publishes_at_once_leave_one_of_them_whole(servers, bundles):
    for _ in range(5):
        clients = [Client(server) for server in servers]
        uploads = [client.upload(bundles.all[n]) for client, n in zip(clients, "12")]
        with ThreadPoolExecutor(2) as pool:
            done = [pool.submit(c.go_live, u, bundles.all[n]) for c, u, n in zip(clients, uploads, "12")]
            assert [d.result(WAIT).status_code for d in done] == [200, 200]
        live = clients[0].get("manifest").headers[VERSION]
        assert _seen(clients[0]) == _seen(clients[1]) == {"12"[uploads.index(live)]}
        # The other one was live before, and stays for those who opened it.
        assert _seen(clients[0], uploads[0]) == {"1"} and _seen(clients[0], uploads[1]) == {"2"}


def test_a_version_takes_no_files_once_it_is_or_was_live(servers, bundles):
    client = Client(servers[0])
    first, second = client.publish(bundles.all["1"]), client.publish(bundles.all["2"])
    for version in (first, second):
        assert client.put("files/a.txt", b"3", version).status_code == 409
    assert client.go_live(first, bundles.all["1"]).status_code == 409
    assert _seen(client) == {"2"} and _seen(client, first) == {"1"}


# ---------------- documents and clients without versions ----------------


def test_a_document_without_versions_is_read_as_before(servers, storage, bundles):
    for rel, data in bundles.all["1"].items():
        storage.place(f"shared/doc/{rel}", data)
    client = Client(servers[0])
    assert _seen(client) == {"1"}
    assert VERSION not in client.get("manifest").headers
    assert _seen(client, "0" * 32) == {410}
    client.publish(bundles.all["2"])
    assert _seen(client) == {"2"}


@pytest.mark.parametrize("manifest_first", [True, False])
def test_an_older_client_changes_the_live_version_file_by_file(servers, storage, bundles, manifest_first):
    client = Client(servers[0])
    client.publish_file_by_file(bundles.all["1"])
    assert set(storage.files()) == {f"shared/doc/{rel}" for rel in bundles.all["1"]}
    live = client.publish(bundles.all["2"])
    files = dict(sorted(bundles.all["3"].items(), key=lambda item: (item[0] == "manifest.json") != manifest_first))
    for rel, data in files.items():
        assert client.put(rel, data).status_code == 200
    seen = _seen(client, routes=[route for route in ROUTES if route != "manifest/files"])
    assert seen == {"3"}
    assert client.get("manifest").headers[VERSION] == live
    listed = client.http.get("/api/library").json()["docs"]
    assert [(d["id"], d["published_at"]) for d in listed] == [("doc", "3")]
    # A manifest that can't be read would hide which version is live.
    assert client.put("manifest.json", b"x").status_code == 409
    assert _seen(client, routes=["manifest"]) == {"3"}


def test_a_manifest_from_outside_does_not_choose_a_version(servers, storage, bundles):
    client = Client(servers[0], "one")
    unfinished = client.upload(bundles.all["2"])
    uploaded = {rel: data for rel, data in storage.files().items() if unfinished in rel}
    manifest = {"paradoc_version": "0", "doc_id": "doc", "live": {"version": unfinished}}
    client.publish_file_by_file({**bundles.all["1"], "manifest.json": json.dumps(manifest).encode()})
    assert _seen(client) == {"1"}
    assert VERSION not in client.get("manifest").headers
    assert {rel: data for rel, data in storage.files().items() if unfinished in rel} == uploaded


# ---------------- how long a version stays ----------------


def _versions(storage) -> set[str]:
    return {rel.split("/")[3] for rel in storage.files() if "/.versions/" in rel}


@pytest.mark.usefixtures("object_times")
def test_a_replaced_version_stays_for_24_hours(servers, storage, bundles, clock):
    client = Client(servers[0])
    first = client.publish(bundles.all["1"])
    clock.ahead += 240 * HOUR  # its files are old when it is replaced
    second = client.upload(bundles.all["2"])
    _touch(storage, second, clock)
    assert client.go_live(second, bundles.all["2"]).status_code == 200
    clock.ahead += 24 * HOUR - 60
    third = client.upload(bundles.all["3"])
    _touch(storage, third, clock)
    assert client.go_live(third, bundles.all["3"]).status_code == 200
    assert _seen(client, first) == {"1"}
    clock.ahead += 120
    fourth = client.upload(bundles.all["1"])
    _touch(storage, fourth, clock)
    assert client.go_live(fourth, bundles.all["1"]).status_code == 200
    assert _seen(client, first) == {410}
    assert _seen(client, second) == {"2"} and _seen(client, third) == {"3"} and _seen(client) == {"1"}
    assert _versions(storage) == {second, third, fourth}


def _touch(storage, version, clock):
    """Give the files of an upload the server's time."""
    if isinstance(storage, Folder):
        for path in storage.root.rglob("*"):
            if version in path.parts and path.is_file():
                os.utime(path, (time.time() + clock.ahead,) * 2)


@pytest.fixture
def object_times(storage, monkeypatch, clock):
    """An in-memory object store takes the system's time: here the listing gives the server's, as of the upload."""
    if isinstance(storage, Folder):
        return
    import datetime

    from paradoc.docstore.s3 import S3DocStore

    written: dict[str, float] = {}
    put, listing = S3DocStore._put_object, S3DocStore._list

    def noted(self, key, data):
        put(self, key, data)
        written[key] = clock.ahead

    def shifted(self, prefix):
        for batch in listing(self, prefix):
            yield [
                {**o, "last_modified": o["last_modified"] + datetime.timedelta(seconds=written.get(o["path"], 0))}
                for o in batch
            ]

    monkeypatch.setattr(S3DocStore, "_put_object", noted)
    monkeypatch.setattr(S3DocStore, "_list", shifted)


@pytest.mark.usefixtures("object_times")
def test_an_unfinished_upload_goes_24_hours_after_its_last_file(servers, storage, bundles, clock):
    client, other = Client(servers[0]), Client(servers[1])
    client.publish(bundles.all["1"])
    unfinished = client.upload({"manifest.json": b"{}", "files/a": b"a"})
    clock.ahead += 20 * HOUR
    client.upload({"files/b": b"b"}, unfinished)
    if isinstance(storage, Folder):
        (last,) = storage.root.glob(f"*/*/.versions/{unfinished}/files/b")
        os.utime(last, (time.time() + clock.ahead,) * 2)
    for later, kept in ((23.9, True), (0.2, False)):
        clock.ahead += later * HOUR
        upload = other.upload(bundles.all["2"])
        _touch(storage, upload, clock)
        assert other.go_live(upload, bundles.all["2"]).status_code == 200
        assert (unfinished in _versions(storage)) is kept
    assert _seen(client) == {"2"}


@pytest.mark.usefixtures("object_times")
def test_an_upload_near_its_end_is_not_made_live(servers, storage, bundles, clock):
    """A clean-up in another process may take it for abandoned at the same moment."""
    client = Client(servers[0])
    client.publish(bundles.all["1"])
    upload = client.upload(bundles.all["2"])
    clock.ahead += 22.9 * HOUR
    assert upload in _versions(storage)
    clock.ahead += 0.2 * HOUR
    res = client.go_live(upload, bundles.all["2"])
    assert res.status_code == 409 and "upload the files again" in res.json()["detail"]
    clock.ahead -= 0.2 * HOUR
    assert client.go_live(upload, bundles.all["2"]).status_code == 200


@pytest.mark.usefixtures("object_times")
def test_the_files_beside_the_first_version_go_after_24_hours(servers, storage, bundles, clock):
    client = Client(servers[0], "one", "user:me")
    client.publish_file_by_file(bundles.all["1"])
    first = client.publish(bundles.all["2"])
    folder = f"users/{USERS['paradoc_one'].id}/doc"
    assert f"{folder}/files/a.txt" in storage.files()
    clock.ahead += 25 * HOUR
    upload = client.upload(bundles.all["3"])
    _touch(storage, upload, clock)
    assert client.go_live(upload, bundles.all["3"]).status_code == 200
    beside = [rel for rel in storage.files() if "/.versions/" not in rel]
    assert beside == [f"{folder}/manifest.json"]
    assert _seen(client, first) == {"2"} and _seen(client) == {"3"}


def test_a_clean_up_that_fails_does_not_fail_the_publish(servers, bundles, monkeypatch, caplog):
    def fail(*args):
        raise OSError("busy")

    monkeypatch.setattr(servers[0].store, "_stored_entries", lambda *a: _entries(*a) if len(a) == 3 else fail())
    _entries = type(servers[0].store)._stored_entries.__get__(servers[0].store)
    client = Client(servers[0])
    client.publish(bundles.all["1"])
    assert "the next publish tries again" in caplog.text
    assert _seen(client) == {"1"}


# ---------------- listing and deleting ----------------


def test_only_live_documents_are_listed(servers, storage, bundles):
    client = Client(servers[0])

    def listed():
        docs = client.http.get("/api/docs").json()
        landing = [d["id"] for d in client.http.get("/api/landing").json()["shared"]]
        library = client.http.get("/api/library?sizes=1").json()["docs"]
        assert docs["docs"] == docs["groups"][0]["docs"] == landing == [d["id"] for d in library]
        return [(d["id"], d["file_count"], d["published_at"]) for d in library]

    upload = client.upload(bundles.all["1"])
    assert listed() == []
    assert client.go_live(upload, bundles.all["1"]).status_code == 200
    client.upload(bundles.all["2"])
    assert listed() == [("doc", len(bundles.all["1"]), "1")]


def test_a_delete_removes_all_versions(servers, storage, bundles):
    client = Client(servers[0])
    client.publish_file_by_file(bundles.all["1"])
    versions = [client.publish(bundles.all[n]) for n in "23"]
    client.upload(bundles.all["1"])
    assert _seen(client) == {"3"}
    assert client.delete().status_code == 200
    assert storage.files() == {}
    assert _seen(client, versions[0], ["manifest", "tables", "tables/t", "files/a.txt"]) == {410}
    assert client.delete().status_code == 404
    client.publish(bundles.all["1"])
    assert _seen(client) == {"1"}


@pytest.mark.parametrize("scope", ["shared", "user:me", f"project:{PROJECT}"])
@pytest.mark.parametrize("version", [None, "0" * 32], ids=["file-by-file", "as-a-version"])
def test_a_delete_and_a_store_at_once_leave_no_half_document(servers, storage, scope, version):
    """What is stored after the delete stays, what was there before is gone, and neither ends in an error."""
    client, other = Client(servers[0], scope=scope), Client(servers[1], scope=scope)
    for round_ in range(6):
        for i in range(15):
            assert client.put(f"files/{i}/old", b"").status_code == 200
        stop, codes, started = threading.Event(), set(), threading.Event()

        def store(number, server):
            uploader, i = Client(server, scope=scope), 0
            while not stop.is_set():
                codes.add(uploader.put(f"files/{i % 7}/new-{number}", b"", version).status_code)
                started.set()
                i += 1

        with ThreadPoolExecutor(2) as pool:
            running = [pool.submit(store, n, server) for n, server in enumerate(servers)]
            try:
                assert started.wait(WAIT)
                assert other.delete().status_code == 200
            finally:
                stop.set()
            [task.result(WAIT) for task in running]
        assert codes == {200}
        assert [rel for rel in storage.files() if rel.endswith("/old")] == []


# ---------------- `.versions` in paths ----------------

SOME = "0" * 32


@pytest.mark.parametrize("scope", ["shared", "user:me", f"project:{PROJECT}"])
@pytest.mark.parametrize("upload", [None, "1" * 32], ids=["live", "version"])
@pytest.mark.parametrize(
    "rel",
    [
        ".versions",
        f".versions/{SOME}/manifest.json",
        f"%2Eversions%2F{SOME}%2Fmanifest.json",
        f"%2E/.versions/{SOME}/a",
        f".Versions/{SOME}/a",
        f".versions./{SOME}/a",
        f".versions%20/{SOME}/a",
        f".versions::$DATA/{SOME}/a",
        f"%5C.versions%5C{SOME}%5Ca",
        f"static%2F..%2F.versions%2F{SOME}%2Fa",
        f"%2E%2E/{SOME}/a",
        f"%2E%2E%2F%2E%2E%2F.versions%2F{SOME}%2Fa",
        CLAIM,
    ],
)
def test_nothing_is_written_below_the_versions_by_its_path(servers, storage, scope, upload, rel):
    client = Client(servers[0], scope=scope)
    res = client.put(rel, b"x", upload)
    if res.status_code == 200:  # an odd name that is a plain file here
        (stored,) = storage.files()
        assert ".versions" not in stored.replace("/.versions/" + str(upload) + "/", "/").split("/")
    else:
        assert res.status_code == 400
        assert storage.files() == {}


@pytest.mark.parametrize(
    "upload", ["", "x", "0" * 31, "0" * 33, "A" * 32, "..", "%2E%2E%2F" + "0" * 26, "0" * 31 + "%0A"]
)
def test_only_the_strict_form_of_a_version_id_is_taken(servers, storage, upload):
    client = Client(servers[0])
    assert client.put("files/a", b"x", upload).status_code == 400
    assert client.get("manifest", upload).status_code == 400
    assert storage.files() == {}


@pytest.mark.parametrize("doc", [".versions", "%2Eversions", ".Versions", ".versions."])
def test_the_versions_are_no_document(servers, storage, doc):
    client = Client(servers[0], doc=doc)
    assert client.put("manifest.json", b"{}").status_code == 400
    assert client.put("manifest.json", b"{}", SOME).status_code == 400
    assert client.go_live(SOME, {"manifest.json": b"{}"}).status_code == 400
    assert client.delete().status_code == 400
    assert client.get("manifest").status_code == 404
    assert storage.files() == {}


def test_a_version_is_only_read_as_a_version(servers, storage, bundles):
    client = Client(servers[0])
    for doc in ("doc", "static", "files"):
        Client(servers[0], doc=doc).publish_file_by_file({"files/a.txt": b"x", "static/tables.json": b"{}"})
    version = client.publish(bundles.all["2"])
    client.upload(bundles.all["3"], SOME)
    below = f".versions/{SOME}"
    for prefix in ("/api/docs", "/api/scopes/shared/docs"):
        for address in (
            f"doc/files/{below}/files/a.txt",
            f"doc/files/%2E%2E%2F{below}/files/a.txt",
            f"doc/files/%2E%2E%2F%2E%2E%2F{SOME}/files/a.txt",
            f"doc/files/%5C..%5C{below}/files/a.txt",
            f"doc%2F{below}/files/a.txt",
            f"doc%5C.versions%5C{SOME}/files/a.txt",
            f"%2E/files/files/../doc/{below}/files/a.txt",
            f"doc/3d/m/fea/%2E%2E%2F%2E%2E%2F%2E%2E%2F%2E%2E%2F{SOME}/files/a.txt",
            f"doc/plots/%2E%2E%2F%2E%2E%2F{SOME}/figure",
        ):
            for query in ("", f"?version={version}"):
                res = client.http.get(f"{prefix}/{address}{query}")
                assert res.status_code in (404, 410) and res.text != "3", address
        for doc in ("doc", "%2E", "doc%5C.versions"):
            listed = client.http.get(f"{prefix}/{doc}/manifest/files").json()["files"]
            assert [f for f in listed if ".versions" in f["rel_path"]] == []


@pytest.mark.parametrize("path", [f".versions/{SOME}/files/a.txt", f"../{SOME}/files/a.txt", f"../../{CLAIM}", CLAIM])
@pytest.mark.parametrize("as_version", [True, False])
def test_a_database_does_not_lead_to_another_version(servers, storage, bundles, path, as_version):
    client = Client(servers[0])
    client.upload(bundles.all["3"], SOME)
    storage.place(f"shared/doc/{CLAIM}", b"claim")
    files = bundles.make("1", image_path=path, glb_path=path)
    client.publish(files) if as_version else client.publish_file_by_file(files)
    assert client.get("3d/m/meta").status_code == 200
    assert [client.get(f"3d/m/{kind}").status_code for kind in ("poster", "blob")] == [404, 404]


# ---------------- who may make a version live ----------------


def _claim(storage) -> bytes | None:
    return storage.files().get(f"shared/doc/{CLAIM}")


def test_the_uploader_publishes_again_and_others_do_not(servers, storage, bundles):
    one, two = Client(servers[0], "one"), Client(servers[1], "two")
    one.publish(bundles.all["1"])
    claim = _claim(storage)
    one.publish(bundles.all["2"])
    assert claim and _claim(storage) == claim
    before = storage.files()
    assert two.put("manifest.json", b"{}", uuid.uuid4().hex).status_code == 403
    ready = one.upload(bundles.all["3"])
    res = two.go_live(ready, bundles.all["3"])
    assert res.status_code == 403 and "another document id" in res.json()["detail"]
    assert {rel: data for rel, data in storage.files().items() if ready not in rel} == before
    assert _seen(one) == {"2"}


def test_the_uploaders_hour_counts_from_the_first_file(servers, storage, bundles, clock):
    one = Client(servers[0], "one")
    one.publish(bundles.all["1"])
    clock.ahead += HOUR - 60
    one.publish(bundles.all["2"])
    ready = one.upload(bundles.all["3"])
    clock.ahead += 61
    assert one.put("files/a.txt", b"3", ready).status_code == 403
    assert one.go_live(ready, bundles.all["3"]).status_code == 403
    assert _seen(one) == {"2"}


@pytest.mark.parametrize("change", ["publish", "file"])
def test_an_admins_change_ends_the_uploaders_time(servers, storage, bundles, change):
    one, admin = Client(servers[0], "one"), Client(servers[1])
    one.publish(bundles.all["1"])
    ready = one.upload(bundles.all["2"])
    # Neither an admin's upload nor a refused switch has changed the document yet.
    started = admin.upload({"manifest.json": bundles.all["3"]["manifest.json"]})
    assert admin.go_live(started, bundles.all["3"]).status_code == 409
    assert one.put("files/a.txt", b"2", ready).status_code == 200
    if change == "publish":
        admin.publish(bundles.all["3"])
    else:
        assert admin.put("files/a.txt", b"3").status_code == 200
    assert one.go_live(ready, bundles.all["2"]).status_code == 403
    assert one.put("files/a.txt", b"2", ready).status_code == 403
    assert one.get("files/a.txt").text == "3"


def test_an_admins_first_upload_keeps_the_id(servers, bundles):
    Client(servers[0]).upload({"manifest.json": b"{}"})
    assert Client(servers[1], "one").put("manifest.json", b"{}", uuid.uuid4().hex).status_code == 403


def test_a_first_file_that_fails_leaves_the_id_free(servers, storage, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(servers[0].store, "put_bundle_file", fail)
        with pytest.raises(OSError, match="no space"):
            Client(servers[0], "one").put("manifest.json", b"{}", SOME)
    assert storage.files() == {}
    assert Client(servers[1], "two").put("manifest.json", b"{}", SOME).status_code == 200


def test_files_of_a_first_upload_go_to_two_servers_at_once(servers, storage):
    clients = [Client(server, "one") for server in servers]
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda i: clients[i % 2].put(f"files/{i}", b"", SOME).status_code, range(24)))
    assert codes == [200] * 24
    assert len(storage.files()) == 25


CHANGES = {
    "replace-by-publish": lambda admin, files: admin.publish(files),
    "replace-a-file": lambda admin, files: admin.put("files/a.txt", files["files/a.txt"]).status_code == 200,
    "delete": lambda admin, files: admin.delete().status_code == 200,
}


@pytest.mark.parametrize("first", [True, False], ids=["first-publish", "publish-again"])
@pytest.mark.parametrize("change", CHANGES)
def test_an_admins_change_in_another_process_is_not_overwritten(servers, storage, bundles, monkeypatch, change, first):
    """The change comes after the claim was looked at for the last time, just before the write that switches."""
    one, admin = Client(servers[0], "one"), Client(servers[1])
    if not first:
        one.publish(bundles.all["1"])
    ready = one.upload(bundles.all["2"])
    store, pool = servers[0].store, ThreadPoolExecutor(1)
    write, changing = store._write_root, []

    def changed_before_the_switch(doc_id, scope, data, expected):
        if ready.encode() in data and not changing:
            changing.append(pool.submit(CHANGES[change], admin, bundles.all["3"]))
            try:
                changing[0].result(0.5)
            except StillRunning:
                pass  # it waits for this one to end
        return write(doc_id, scope, data, expected)

    monkeypatch.setattr(store, "_write_root", changed_before_the_switch)
    code = one.go_live(ready, bundles.all["2"]).status_code
    assert changing[0].result(WAIT)
    pool.shutdown()
    if change == "delete":
        assert code in (200, 409, 403)
        left = {rel: data for rel, data in storage.files().items() if b"placeholder" not in data}
        assert left == {}
        assert _seen(one, routes=["manifest", "files/a.txt"]) == {404}
        assert admin.http.get("/api/docs").json()["docs"] == []
        # The id is free.
        Client(servers[1], "two").publish(bundles.all["1"])
    else:
        assert code in (200, 403)
        assert admin.get("files/a.txt").text == "3"
        assert one.go_live(ready, bundles.all["2"]).status_code == 403


@pytest.mark.parametrize("change", ["replace-a-file", "delete"])
def test_a_file_of_the_uploader_does_not_land_after_an_admins_change(tmp_path, servers, storage, monkeypatch, change):
    """As above, for a client that sends file by file, in a folder."""
    if not isinstance(storage, Folder):
        pytest.skip("an object store has no lock among processes")
    one, admin = Client(servers[0], "one"), Client(servers[1])
    assert one.put("files/a.txt", b"1").status_code == 200
    put, changing, pool = servers[0].store.put_bundle_file, [], ThreadPoolExecutor(1)

    def changed_before(*args, **kwargs):
        changing.append(pool.submit(CHANGES[change], admin, {"files/a.txt": b"3"}))
        with pytest.raises(StillRunning):
            changing[0].result(0.3)
        return put(*args, **kwargs)

    monkeypatch.setattr(servers[0].store, "put_bundle_file", changed_before)
    assert one.put("files/a.txt", b"2").status_code == 200
    assert changing[0].result(WAIT)
    pool.shutdown()
    assert (admin.get("files/a.txt").text == "3") if change == "replace-a-file" else (storage.files() == {})


@pytest.mark.parametrize("scope", ["user:me", f"project:{PROJECT}"])
def test_a_delete_in_another_process_during_a_first_publish(servers, storage, bundles, monkeypatch, scope):
    client, other = Client(servers[0], scope=scope), Client(servers[1], scope=scope)
    upload = client.upload(bundles.all["1"])
    store, pool, deleting = servers[0].store, ThreadPoolExecutor(1), []
    write = store._write_root

    def deleted_before(*args):
        deleting.append(pool.submit(other.delete))
        try:
            deleting[0].result(0.5)
        except StillRunning:
            pass
        return write(*args)

    monkeypatch.setattr(store, "_write_root", deleted_before)
    assert client.go_live(upload, bundles.all["1"]).status_code in (200, 409)
    assert deleting[0].result(WAIT).status_code == 200
    pool.shutdown()
    assert storage.files() == {}


def test_a_file_stored_during_a_delete_does_not_block_the_id(servers, storage, bundles, monkeypatch):
    """The delete, in another process, has listed the files before this one arrives."""
    one, admin = Client(servers[0], "one"), Client(servers[1])
    upload = one.upload({"manifest.json": bundles.all["1"]["manifest.json"]})
    store, pool, deleting = servers[0].store, ThreadPoolExecutor(1), []
    put = store.put_bundle_file

    def deleted_before(*args, **kwargs):
        deleting.append(pool.submit(admin.delete))
        try:
            deleting[0].result(0.5)
        except StillRunning:
            pass
        return put(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store, "put_bundle_file", deleted_before)
        assert one.put("files/a", b"a", upload).status_code in (200, 403)
        assert deleting[0].result(WAIT).status_code == 200
    pool.shutdown()
    assert storage.files() == {}
    Client(servers[0], "two").publish(bundles.all["1"])


def test_a_change_waits_for_another_process_only_so_long(servers, storage, monkeypatch):
    if not isinstance(storage, Folder):
        pytest.skip("folders only")
    from paradoc.docstore import _locks

    monkeypatch.setattr(_locks, "LOCK_WAIT_S", 0.1)
    client, shared = Client(servers[0]), Scope.shared()
    with ThreadPoolExecutor(1) as pool, servers[1].store._alone("doc", shared):
        for request in (lambda: client.put("a"), client.delete, lambda: client.go_live(SOME, {"manifest.json": b""})):
            assert pool.submit(request).result(WAIT).status_code == 503
    assert storage.files() == {}
    assert client.put("a").status_code == 200
    assert not (storage.root / ".uploads").exists()


def test_a_storage_that_can_not_be_written_is_told_at_once(servers, storage):
    if not isinstance(storage, Folder) or os.name == "nt" or os.geteuid() == 0:
        pytest.skip("folders with permissions only")
    storage.root.chmod(0o500)
    started = time.monotonic()
    try:
        assert Client(servers[0]).put("files/a").status_code >= 400
    finally:
        storage.root.chmod(0o700)
    assert time.monotonic() - started < WAIT


def test_a_waiting_process_is_not_overtaken_again_and_again(tmp_path):
    from paradoc.docstore._locks import DocLocks

    busy, waiting = DocLocks(tmp_path / "locks"), DocLocks(tmp_path / "locks")
    turns, begun, done = [], threading.Event(), threading.Event()

    def change_after_change():
        while not done.is_set() and len(turns) < 1000:
            with busy.alone("doc"):
                turns.append(done.is_set())
                begun.set()
                time.sleep(0.02)

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(change_after_change)
        assert begun.wait(WAIT)
        with waiting.alone("doc"):
            taken = len(turns)
            done.set()
        running.result(WAIT)
    assert taken < 15
    assert not (tmp_path / "locks").exists()


def test_a_storage_without_conditional_writes_still_publishes(tmp_path, bundles, monkeypatch):
    objects = Objects(tmp_path, monkeypatch)
    import obstore
    from obstore.exceptions import GenericError

    put = obstore.put

    def refusing(store, key, data, *, mode="overwrite", **kwargs):
        if mode != "overwrite":
            raise GenericError("Server returned non-2xx status code: 501 Not Implemented")
        return put(store, key, data, **kwargs)

    monkeypatch.setattr(obstore, "put", refusing)
    monkeypatch.delenv("PARADOC_AUTH_ENABLED", raising=False)
    client = Client(SimpleNamespace(app=create_app(doc_store=objects.store("a"))))
    for n in "12":
        client.publish(bundles.all[n])
        assert _seen(client) == {n}


def test_another_error_of_the_storage_does_not_make_a_write_unconditional(tmp_path, bundles, monkeypatch):
    objects = Objects(tmp_path, monkeypatch)
    import obstore
    from obstore.exceptions import GenericError

    client = Client(SimpleNamespace(app=create_app(doc_store=objects.store("a"))))
    client.http = TestClient(client.http.app, raise_server_exceptions=False)
    live = client.publish(bundles.all["1"])
    upload, put = client.upload(bundles.all["2"]), obstore.put

    def failing(store, key, data, *, mode="overwrite", **kwargs):
        if mode != "overwrite":
            raise GenericError("Error performing PUT in 501.501µs - Server returned non-2xx status code: 500 Internal")
        return put(store, key, data, **kwargs)

    monkeypatch.setattr(obstore, "put", failing)
    assert client.go_live(upload, bundles.all["2"]).status_code == 500
    assert client.get("manifest").headers[VERSION] == live


def test_an_unexpected_folder_beside_the_versions_does_no_harm(servers, storage, bundles):
    client = Client(servers[0])
    client.publish(bundles.all["1"])
    storage.place("shared/doc/.versions/odd", b"x")
    storage.place("shared/doc/.versions/other/a", b"x")
    client.publish(bundles.all["2"])
    assert _seen(client) == {"2"}
    assert client.delete().status_code == 200
    assert storage.files() == {}
